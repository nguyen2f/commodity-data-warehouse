/*
 * Harness cho differential test Property 13 (dwh-html-dashboard).
 *
 * Cách dùng: node node_harness.js <đường dẫn dashboard_core.js>
 * - Nạp DashCore bằng require từ process.argv[2].
 * - Đọc stdin theo dòng; mỗi dòng là một yêu cầu JSON {"fn": "<tên hàm DashCore>", "args": [...]}.
 * - Ghi đúng một dòng JSON cho mỗi yêu cầu, cùng thứ tự: {"ok": <kết quả>} hoặc
 *   {"error": "<tên lớp lỗi>"} khi hàm ném lỗi hoặc yêu cầu sai.
 * Không mở mạng, không đọc file nào khác ngoài dashboard_core.js.
 */
"use strict";

var path = require("path");
var readline = require("readline");

var corePath = process.argv[2];
if (!corePath) {
  process.stderr.write("thiếu đường dẫn dashboard_core.js\n");
  process.exit(2);
}
var DashCore = require(path.resolve(corePath));

function handle(line) {
  var req;
  try {
    req = JSON.parse(line);
  } catch (e) {
    return { error: "BadRequest" };
  }
  var fn = req && typeof req.fn === "string" && Object.prototype.hasOwnProperty.call(DashCore, req.fn)
    ? DashCore[req.fn] : null;
  if (typeof fn !== "function" || !Array.isArray(req.args)) return { error: "BadRequest" };
  try {
    var out = fn.apply(null, req.args);
    return { ok: out === undefined ? null : out };
  } catch (e) {
    return { error: (e && e.name) || "Error" };
  }
}

var rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity, terminal: false });
rl.on("line", function (line) {
  if (line.length === 0) return;
  process.stdout.write(JSON.stringify(handle(line)) + "\n");
});
rl.on("close", function () {
  process.exit(0);
});
