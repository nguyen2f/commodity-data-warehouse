/*
 * UI_Smoke_Harness (dwh-dashboard-ui, design mục 6).
 *
 * Cách dùng: node ui_smoke_harness.js <dashboard_core.js> <dashboard_ui.js>
 * - Đọc một JSON từ stdin: {"tree": <cây body của Shell, có Data_Block>, "actions": [...]}.
 * - Dựng DOM_Stub (dom_stub.js cùng thư mục), tạo context vm chỉ có document, Blob, URL, setTimeout,
 *   clearTimeout, console (console ghi ra stderr); chạy Dashboard_Core rồi Dashboard_UI trong context đó.
 * - Chụp snapshot sau khi nạp ("action": -1) và sau mỗi action ("action": i, chỉ số trong "actions").
 * - Ghi một JSON ra stdout: {"error": null | "<tên lớp>: <thông điệp>", "snapshots": [{"action", "tree"
 *   [, "skipped": true]}], "downloads": [{"name", "text"}]}.
 *   Lỗi đầu tiên (khi nạp, khi chạy action, hoặc ngoại lệ trong trình xử lý sự kiện/hẹn giờ) dừng các
 *   action còn lại; snapshot đến thời điểm đó vẫn được trả.
 *
 * Action: {"do": "click"|"change"|"input"|"key"|"mousemove"|"mouseenter"|"mouseleave"|"focus"|"blur"|"flush",
 *          "target": <selector>, "value"?, "key"?, "clientX"?, "clientY"?, "optional"?}
 * - change/input: gán value (select: chọn option có value đó; radio/checkbox với value boolean: gán checked)
 *   rồi phát sự kiện cùng tên, nổi bọt. key: phát keydown. flush: chạy hết hàng đợi hẹn giờ.
 * Selector: {"id": …} | {"name": …, "value": …} (input) |
 *           {"within": <id hoặc null = body>, "tag": …, "cls"?: "<class, cách nhau bởi khoảng trắng>",
 *            "text"?: <textContent sau trim, so bằng>, "nth"?: n}
 * Không tìm thấy đích (hoặc select không có option mang value): action có "optional": true thì bỏ qua
 * (snapshot có "skipped": true), ngược lại là lỗi "TargetNotFound".
 * Không mở mạng, không đọc file nào ngoài hai asset (và module dom_stub.js của chính harness).
 */
"use strict";
var fs = require("fs");
var path = require("path");
var vm = require("vm");
var stub = require(path.join(__dirname, "dom_stub.js"));

var corePath = process.argv[2];
var uiPath = process.argv[3];
if (!corePath || !uiPath) {
  process.stderr.write("cách dùng: node ui_smoke_harness.js <dashboard_core.js> <dashboard_ui.js>\n");
  process.exit(2);
}

function errText(err) {
  if (err && typeof err === "object" && typeof err.name === "string") {
    return err.name + ": " + String(err.message);
  }
  return "Error: " + String(err);
}

function hasClasses(node, cls) {
  var want = String(cls).split(/\s+/).filter(Boolean);
  var have = (node.getAttribute("class") || "").split(/\s+/);
  return want.every(function (c) { return have.indexOf(c) >= 0; });
}

function resolve(doc, sel) {
  if (!sel || typeof sel !== "object") { return null; }
  if (typeof sel.id === "string") { return doc.getElementById(sel.id); }
  if (typeof sel.name === "string") {
    var inputs = doc.body.getElementsByTagName("input");
    for (var i = 0; i < inputs.length; i++) {
      if (inputs[i].name === sel.name && (sel.value === undefined || inputs[i].value === String(sel.value))) {
        return inputs[i];
      }
    }
    return null;
  }
  if (typeof sel.tag === "string") {
    var root = sel.within === null || sel.within === undefined ? doc.body : doc.getElementById(sel.within);
    if (!root) { return null; }
    var list = root.getElementsByTagName(sel.tag).filter(function (n) {
      if (sel.cls !== undefined && !hasClasses(n, sel.cls)) { return false; }
      if (sel.text !== undefined && n.textContent.trim() !== String(sel.text)) { return false; }
      return true;
    });
    var nth = typeof sel.nth === "number" ? sel.nth : 0;
    return nth >= 0 && nth < list.length ? list[nth] : null;
  }
  return null;
}

function setValue(node, value) {
  if (value === undefined) { return true; }
  if (node.tagName === "SELECT") {
    var ok = node.options.some(function (o) { return o.value === String(value); });
    if (!ok) { return false; }
    node.value = String(value);
    return true;
  }
  if (typeof value === "boolean" && node.tagName === "INPUT") {
    node.checked = value;
    return true;
  }
  node.value = value;
  return true;
}

/* Trả false khi không có đích (action bị bỏ qua hoặc lỗi TargetNotFound). */
function perform(env, act) {
  var doc = env.document;
  if (!act || typeof act.do !== "string") { throw new TypeError("action không hợp lệ"); }
  if (act.do === "flush") { env.flush(); return true; }
  var node = resolve(doc, act.target);
  if (!node) { return false; }
  switch (act.do) {
    case "click": node.click(); return true;
    case "change":
    case "input":
      if (!setValue(node, act.value)) { return false; }
      env.fire(node, act.do);
      return true;
    case "key": env.fire(node, "keydown", { key: act.key }); return true;
    case "mousemove":
    case "mouseenter":
    case "mouseleave":
      env.fire(node, act.do, { clientX: act.clientX, clientY: act.clientY });
      return true;
    case "focus": node.focus(); return true;
    case "blur": node.blur(); return true;
    default: throw new TypeError("action không hỗ trợ: " + act.do);
  }
}

function run(input) {
  var out = { error: null, snapshots: [], downloads: [] };
  var env;
  try {
    env = stub.makeEnvironment(input.tree);
  } catch (err) {
    out.error = errText(err);
    return out;
  }
  out.downloads = env.downloads;
  function log() {
    process.stderr.write(Array.prototype.map.call(arguments, String).join(" ") + "\n");
  }
  var ctx = vm.createContext({
    document: env.document,
    Blob: env.Blob,
    URL: env.URL,
    setTimeout: env.setTimeout,
    clearTimeout: env.clearTimeout,
    console: Object.freeze({ log: log, info: log, warn: log, error: log, debug: log })
  });
  function failed() {
    if (env.errors.length) { out.error = errText(env.errors[0]); return true; }
    return false;
  }
  function snap(i, extra) {
    var s = { action: i, tree: stub.serialize(env.document.body) };
    if (extra) { s.skipped = true; }
    out.snapshots.push(s);
  }
  try {
    vm.runInContext(fs.readFileSync(path.resolve(corePath), "utf8"), ctx, { filename: "dashboard_core.js", timeout: 30000 });
    vm.runInContext(fs.readFileSync(path.resolve(uiPath), "utf8"), ctx, { filename: "dashboard_ui.js", timeout: 30000 });
  } catch (err) {
    out.error = errText(err);
    return out;
  }
  if (failed()) { return out; }
  snap(-1, false);
  var actions = Array.isArray(input.actions) ? input.actions : [];
  for (var i = 0; i < actions.length; i++) {
    var found;
    try {
      found = perform(env, actions[i]);
    } catch (err) {
      out.error = errText(err);
      return out;
    }
    if (failed()) { return out; }
    if (!found && !(actions[i] && actions[i].optional === true)) {
      out.error = "TargetNotFound: action " + i + " " + JSON.stringify(actions[i].target);
      return out;
    }
    snap(i, !found);
  }
  return out;
}

var chunks = [];
process.stdin.on("data", function (c) { chunks.push(c); });
process.stdin.on("end", function () {
  var input;
  try {
    input = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch (e) {
    process.stderr.write("stdin không phải JSON hợp lệ\n");
    process.exitCode = 2;
    return;
  }
  process.stdout.write(JSON.stringify(run(input)));
});
