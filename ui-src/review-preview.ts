import DOMPurify from "dompurify";
import { marked } from "marked";

export function previewMode(path: string): "html" | "markdown" | "csv" | "tsv" | "" {
  const ext = path.split(".").pop()?.toLowerCase();
  if (ext === "html" || ext === "htm") return "html";
  if (ext === "md" || ext === "markdown") return "markdown";
  if (ext === "csv" || ext === "tsv") return ext;
  return "";
}

export function readTable(text: string, separator: string, maxRows = 300, maxColumns = 80) {
  const rows: string[][] = [];
  let row: string[] = [], field = "", quoted = false, truncated = false;
  const fieldEnd = () => {
    if (row.length < maxColumns) row.push(field);
    else truncated = true;
    field = "";
  };
  const rowEnd = () => { fieldEnd(); rows.push(row); row = []; };
  const content = text.replace(/^\ufeff/, "").replace(/\r\n?/g,"\n");
  for (let i=0; i<content.length; i++) {
    if (rows.length >= maxRows) {truncated = true; break;}
    const c = content[i];
    if (quoted && c === '"' && content[i+1] === '"') {field += '"'; i++;}
    else if (c === '"' && (quoted || !field)) quoted = !quoted;
    else if (!quoted && c === separator) fieldEnd();
    else if (!quoted && c === "\n") rowEnd();
    else field += c;
  }
  if (row.length || field || (content && !content.endsWith("\n") && rows.length < maxRows)) rowEnd();
  return {rows,truncated,unclosed:quoted};
}

export function renderTextPreview(parent: HTMLElement, path: string, text: string) {
  const mode = previewMode(path);
  if (mode === "csv" || mode === "tsv") {
    const {rows,truncated,unclosed} = readTable(text, mode === "csv" ? "," : "\t");
    const table = document.createElement("table");
    table.className = "hub-editor-table";
    for (const [index,row] of rows.entries()) {
      const tr = table.insertRow();
      for (const field of row) {
        const cell = document.createElement(index ? "td" : "th");
        cell.textContent = field;
        tr.append(cell);
      }
    }
    parent.replaceChildren(table);
    return [truncated ? "仅预览前 300 行、80 列" : rows.length + " 行",unclosed && "检测到未闭合的引号"].filter(Boolean).join(" · ");
  }
  if (!mode) throw new Error("暂不支持此格式的预览");
  const markup = mode === "markdown" ? marked.parse(text,{async:false,gfm:true}) : text;
  // Parse in an inert template first. Retain text formatting only, with no URL-bearing attributes.
  const inert = document.createElement("template");
  inert.innerHTML = markup;
  const fragment = DOMPurify.sanitize(inert.content, {
    ALLOWED_TAGS: "main article section header footer nav blockquote div span pre code kbd samp p h1 h2 h3 h4 h5 h6 hr br b i u em strong small sub sup del s details summary ul ol li dl dt dd table caption thead tbody tfoot tr th td".split(" "),
    ALLOWED_ATTR: ["colspan","rowspan","start"],
    ALLOW_DATA_ATTR:false, ALLOW_ARIA_ATTR:false, RETURN_DOM_FRAGMENT:true,
  });
  if (!fragment) throw new Error("无法清理文档内容。");
  inert.content.replaceChildren(fragment);
  const frame = document.createElement("iframe");
  frame.title = "静态文档预览";
  frame.setAttribute("sandbox", "");
  frame.referrerPolicy = "no-referrer";
  frame.srcdoc = `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'">
    <style>
    :root{color-scheme:light dark}body{max-width:850px;margin:0 auto;padding:20px;font:15px/1.65 system-ui;overflow-wrap:anywhere}
    table{display:block;border-collapse:collapse;overflow:auto}th,td{padding:5px 9px;border:1px solid #8992a564}
    pre,code,blockquote{background:#8293a51f;border-radius:5px;padding:2px 4px}
    pre{padding:10px;overflow:auto}blockquote{margin:0 0 12px;border-left:3px solid #5998d8;padding:4px 14px}
    </style>` + inert.innerHTML;
  parent.replaceChildren(frame);
  return "静态预览 · 已禁用脚本、链接及外部资源";
}

export function renderMedia(parent: HTMLElement, name: string, kind: string, data: string): () => void {
  const info = /^data:([^;,]+);base64,/i.exec(data);
  const type = info?.[1].toLowerCase();
  if (!info || !type || (kind === "pdf" ? type !== "application/pdf" : !/^image\/(?:png|jpe?g|gif|webp|bmp|avif|x-icon)$/.test(type))) {
    throw new Error("无法安全预览此文件类型。");
  }
  if (data.length > 24 * 1024 * 1024) throw new Error("预览内容超出限制。");
  if (kind === "image") {
    const image = document.createElement("img");
    image.alt = name;
    image.src = data;
    image.onclick = () => image.classList.toggle("actual");
    image.title = "点击切换原始尺寸与适应窗口";
    parent.replaceChildren(image);
    return () => image.removeAttribute("src");
  }
  const binary = atob(data.slice(info[0].length));
  if (!binary.startsWith("%PDF-")) throw new Error("文件不是有效的 PDF。");
  const bytes = new Uint8Array(binary.length);
  for (let i=0;i<binary.length;i++) bytes[i] = binary.charCodeAt(i);
  const url = URL.createObjectURL(new Blob([bytes],{type:"application/pdf"}));
  const frame = document.createElement("iframe");
  frame.title = name;
  frame.referrerPolicy = "no-referrer";
  frame.src = url;
  parent.replaceChildren(frame);
  return () => URL.revokeObjectURL(url);
}
