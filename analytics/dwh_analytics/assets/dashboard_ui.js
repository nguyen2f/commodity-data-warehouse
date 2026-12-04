/*
 * Dashboard_UI (dwh-dashboard-ui, design mục 5; dựa trên dwh-html-dashboard).
 *
 * Đọc Data_Block, giữ Filter_State, dựng header (Env_Badge), banner, Filter_Toolbar
 * (preset, khoảng ngày, Áp dụng, Đặt lại, Context_Controls theo tab, Filter_Summary),
 * tab theo mẫu WAI-ARIA, thẻ KPI có dòng phụ "so với kỳ trước", biểu đồ SVG có lưới,
 * nhãn trục và tooltip tự vẽ, bảng có sắp xếp và Xuất CSV.
 * Mọi phép tính lọc, tổng hợp, xếp hạng, sắp xếp, định dạng số, phần trăm, vạch trục và CSV
 * gọi DashCore (assets/dashboard_core.js, đặc tả bởi dashboard_model.py).
 *
 * Quy tắc an toàn:
 * - Giá trị dữ liệu chỉ vào DOM qua textContent hoặc setAttribute với tên thuộc tính literal;
 *   aria-label, aria-hidden luôn là chuỗi cố định của file này.
 * - Không gán thuộc tính style, không trình xử lý sự kiện nội tuyến; định dạng và ẩn hiện qua class CSS.
 * - Chỉ dùng tập DOM của DOM_Stub (design mục 6); không API mạng.
 * - Không dùng chú thích dạng hai dấu gạch chéo: Shell không được chứa chuỗi đó (audit_html).
 *
 * Hợp đồng với Shell (dashboard_html._BODY): span#hdr-env, #hdr-anchor, #hdr-updated,
 * #hdr-generated, div#banners, form#filters với fieldset#f-preset (4 radio name=preset),
 * #f-start, #f-end, #f-apply, #f-reset, #f-context, #f-summary; nav#tabs 3 nút role=tab;
 * section#tab-overview, #tab-members, #tab-contracts. Thiếu phần tử nào thì hiện banner lỗi.
 *
 * Tên thuộc tính dùng với setAttribute: class, viewBox, role, aria-label, aria-selected,
 * aria-sort, type, x, y, x1, y1, x2, y2, cx, cy, r, width, height, points, transform,
 * stroke-dasharray, stroke-dashoffset, text-anchor, tabindex, aria-controls, aria-pressed,
 * aria-live, aria-hidden, aria-labelledby, id, rx, preserveAspectRatio.
 */
(function () {
  "use strict";

  var SVG_NS = "http://www.w3.org/2000/svg";
  var DATA_BLOCK_ID = "dashboard-data";
  var NULL_TEXT = "\u2014";
  var TXT_EMPTY = "Không có dữ liệu";
  var TXT_INVALID = "Khoảng ngày không hợp lệ";
  var TXT_UNKNOWN = "(không xác định)";
  var TXT_UNGROUPED = "(chưa phân loại)";
  var TXT_NO_SOURCE_RECON = "Chưa có kết quả đối soát nguồn";
  var TXT_DATA_ERROR = "Không đọc được dữ liệu dashboard; chạy lại lệnh dashboard";
  var TXT_GROUP_NOTE = "Bộ lọc nhóm hàng hóa chỉ áp cho biểu đồ và bảng theo nhóm; thẻ KPI và biểu đồ đường tính trên toàn thị trường.";
  var TXT_ALL_DATA = "Toàn bộ dữ liệu";
  var TXT_NO_PREV = "Kỳ trước: không có dữ liệu";
  var TXT_VS_PREV = "so với kỳ trước: ";
  var TXT_PICK_CONTRACT = "Chọn một hợp đồng để xem biểu đồ giá đóng cửa";
  var LBL_DAILY = "Khối lượng khớp theo ngày";
  var LBL_DONUT = "Phân bổ khối lượng khớp lệnh theo nhóm hàng hóa";
  var LBL_TOP10 = "Top 10 thành viên theo khối lượng khớp lệnh";
  var LBL_SCATTER = "Số lệnh so với Số lệnh khớp theo thành viên";
  var LBL_CLOSE = "Giá đóng cửa theo ngày";
  var TAB_IDS = ["tab-overview", "tab-members", "tab-contracts"];
  var TAB_NAMES = ["overview", "members", "contracts"];
  var REQUIRED_IDS = ["hdr-env", "hdr-anchor", "hdr-updated", "hdr-generated", "banners", "filters",
    "f-preset", "f-start", "f-end", "f-apply", "f-reset", "f-context", "f-summary", "tabs"].concat(TAB_IDS);
  var DATASET_LABELS = {
    days: "ngày", member_days: "thành viên–ngày", group_days: "nhóm–ngày", ohlc: "OHLC",
    members: "từ điển thành viên", contracts: "từ điển hợp đồng"
  };
  var KPI_DEFS = [
    ["Tổng khối lượng khớp", "match_qty", "match_qty"],
    ["Số dòng khớp", "trade_row_count", "trade_row_count"],
    ["Số lệnh", "order_count", "order_count"],
    ["Số lệnh khớp", "executed_order_count", "executed_order_count"],
    ["Order-to-Trade Ratio", "ratio", "order_to_trade_ratio"]
  ];
  var DIR_TEXT = { up: "\u25B2", down: "\u25BC", flat: "\u25A0" };

  var Core = null;
  var data = null;
  var state = {
    preset: "30", start: "", end: "", range: null,
    groups: null, search: "", contract: null, commodity: null,
    active: "overview", built: {}, dirty: {}, bodies: {}, sort: {}, focusIdx: {}
  };
  var ctl = { presets: [], start: null, end: null, apply: null, reset: null, context: null, summary: null, tabs: [] };
  var searchTimer = null;

  /* ------------------------------------------------------------------ */
  /* Tiện ích DOM                                                         */
  /* ------------------------------------------------------------------ */

  function byId(id) { return document.getElementById(id); }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) { node.setAttribute("class", cls); }
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }

  function clear(node) {
    while (node.firstChild) { node.removeChild(node.firstChild); }
  }

  function emptyBox(text, extra) {
    return el("div", extra ? "empty " + extra : "empty", text || TXT_EMPTY);
  }

  function card(title, span, sub) {
    var box = el("div", "card " + (span || "span-12"));
    var head = el("div", "card-head");
    head.appendChild(el("h3", "card-title", title));
    if (sub) { head.appendChild(el("span", "card-sub", sub)); }
    box.appendChild(head);
    return box;
  }

  function pad2(n) { return n < 10 ? "0" + n : String(n); }

  function keyParts(k) {
    if (typeof k !== "number" || k === -1) { return null; }
    return [Math.floor(k / 10000), Math.floor(k / 100) % 100, k % 100];
  }

  function keyIso(k) {
    var p = keyParts(k);
    return p === null ? null : String(p[0]) + "-" + pad2(p[1]) + "-" + pad2(p[2]);
  }

  function keyDayMonth(k) {
    var p = keyParts(k);
    return p === null ? TXT_UNKNOWN : pad2(p[2]) + "/" + pad2(p[1]);
  }

  function keyFull(k) {
    var p = keyParts(k);
    return p === null ? TXT_UNKNOWN : pad2(p[2]) + "/" + pad2(p[1]) + "/" + String(p[0]);
  }

  function dayLabel(k) {
    var iso = keyIso(k);
    return iso === null ? TXT_UNKNOWN : iso;
  }

  function localText(iso) {
    if (typeof iso !== "string" || !iso) { return NULL_TEXT; }
    var d = new Date(iso);
    if (isNaN(d.getTime())) { return iso; }
    return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) +
      " " + pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }

  function fmt(x) { return Core.fmtNumber(x === undefined ? null : x); }

  function hasWarning(code) {
    return Array.isArray(data.warnings) && data.warnings.indexOf(code) >= 0;
  }

  /* ------------------------------------------------------------------ */
  /* Nhãn từ điển                                                         */
  /* ------------------------------------------------------------------ */

  function memberCode(idx) {
    var m = data.members[idx];
    if (!m || m[2] || m[0] === null || m[0] === "") { return TXT_UNKNOWN; }
    return m[0];
  }

  function memberName(idx) {
    var m = data.members[idx];
    return m && m[1] !== null && m[1] !== undefined ? m[1] : null;
  }

  function memberUnknown(idx) {
    var m = data.members[idx];
    return !m || !!m[2];
  }

  function memberSearchable(idx) {
    var m = data.members[idx];
    return m ? Core.matchesSearch(m[0], m[1], state.search) : false;
  }

  function groupLabel(gi) {
    var g = data.groups[gi];
    if (g === null || g === undefined) { return TXT_UNGROUPED; }
    return g === "" ? TXT_UNKNOWN : g;
  }

  function contractCode(ci) {
    var c = data.contracts[ci];
    if (!c || c[0] === -1 || c[1] === null || c[1] === "") { return TXT_UNKNOWN; }
    return c[1];
  }

  function commodityCodes() {
    var codes = [];
    data.contracts.forEach(function (c) {
      if (c && c[3] !== null && c[3] !== undefined && codes.indexOf(c[3]) < 0) { codes.push(c[3]); }
    });
    codes.sort(Core.compareUtf16);
    return codes;
  }

  function sideLabel(i) {
    var lab = Array.isArray(data.side_labels) ? data.side_labels[i] : null;
    if (!lab) { lab = i === 0 ? "buy_match_qty" : "sell_match_qty"; }
    return hasWarning("SIDE_LABELS_FALLBACK") ? lab : "Khối lượng khớp " + lab;
  }

  /* ------------------------------------------------------------------ */
  /* Khoảng ngày                                                          */
  /* ------------------------------------------------------------------ */

  function isInvalid(r) {
    return r === null || r === undefined || r === Core.INVALID || typeof r !== "object";
  }

  function computeRange() {
    var anchor = data.anchor_date_key === undefined ? null : data.anchor_date_key;
    if (state.preset === "custom") {
      return Core.resolveRange(anchor, "custom", state.start, state.end);
    }
    return Core.resolveRange(anchor, state.preset, null, null);
  }

  function isAll() {
    if (state.preset === "all") { return true; }
    var r = state.range;
    return state.preset !== "custom" && !isInvalid(r) && r.lo == null && r.hi == null;
  }

  function rangeText() {
    var r = state.range;
    if (isInvalid(r)) { return TXT_INVALID; }
    if (r.lo == null && r.hi == null) { return "Khoảng ngày: tất cả (gồm dòng không xác định ngày)"; }
    return "Khoảng ngày: " + (keyIso(r.lo) || NULL_TEXT) + " \u2192 " + (keyIso(r.hi) || NULL_TEXT);
  }

  function csvName(base) {
    var r = state.range;
    var part = "all";
    if (!isInvalid(r) && (r.lo != null || r.hi != null)) {
      part = (r.lo == null ? "all" : String(r.lo)) + "-" + (r.hi == null ? "all" : String(r.hi));
    }
    return base + "_" + part + ".csv";
  }

  /* ------------------------------------------------------------------ */
  /* SVG: phần tử cơ bản                                                  */
  /* ------------------------------------------------------------------ */

  function n1(x) { return (Math.round(x * 10) / 10).toString(); }

  function svgEl(tag, cls) {
    var node = document.createElementNS(SVG_NS, tag);
    if (cls) { node.setAttribute("class", cls); }
    return node;
  }

  function svgRoot(w, h, label) {
    var s = svgEl("svg", "chart");
    s.setAttribute("viewBox", "0 0 " + w + " " + h);
    s.setAttribute("role", "img");
    s.setAttribute("aria-label", label);
    s.setAttribute("preserveAspectRatio", "xMidYMid meet");
    var t = document.createElementNS(SVG_NS, "title");
    t.textContent = label;
    s.appendChild(t);
    return s;
  }

  function svgTitle(node, text) {
    var t = document.createElementNS(SVG_NS, "title");
    t.textContent = text;
    node.appendChild(t);
    return node;
  }

  function svgLine(x1, y1, x2, y2, cls) {
    var l = svgEl("line", cls);
    l.setAttribute("x1", n1(x1));
    l.setAttribute("y1", n1(y1));
    l.setAttribute("x2", n1(x2));
    l.setAttribute("y2", n1(y2));
    return l;
  }

  function svgText(x, y, text, cls, anchor) {
    var t = svgEl("text", cls);
    t.setAttribute("x", n1(x));
    t.setAttribute("y", n1(y));
    if (anchor) { t.setAttribute("text-anchor", anchor); }
    t.textContent = text;
    return t;
  }

  function svgCircle(cx, cy, r, cls) {
    var c = svgEl("circle", cls);
    c.setAttribute("cx", n1(cx));
    c.setAttribute("cy", n1(cy));
    c.setAttribute("r", n1(r));
    return c;
  }

  function svgRect(x, y, w, h, cls, rx) {
    var b = svgEl("rect", cls);
    b.setAttribute("x", n1(x));
    b.setAttribute("y", n1(y));
    b.setAttribute("width", n1(Math.max(w, 0)));
    b.setAttribute("height", n1(Math.max(h, 0)));
    if (rx) { b.setAttribute("rx", n1(rx)); }
    return b;
  }

  function legend(items) {
    var ul = el("ul", "legend");
    items.forEach(function (it) {
      var li = el("li");
      var sw = el("span", "swatch " + it[0]);
      sw.setAttribute("aria-hidden", "true");
      li.appendChild(sw);
      li.appendChild(el("span", null, it[1]));
      ul.appendChild(li);
    });
    return ul;
  }

  function maxPositive(values) {
    var m = 0;
    for (var i = 0; i < values.length; i++) {
      if (typeof values[i] === "number" && isFinite(values[i]) && values[i] > m) { m = values[i]; }
    }
    return m;
  }

  function lastOf(list) { return list[list.length - 1]; }

  /* Chart_Tooltip: g.tip dời bằng transform, ẩn bằng class is-hidden (U2). */
  function makeTip(width, viewW) {
    var g = svgEl("g", "tip is-hidden");
    g.setAttribute("aria-hidden", "true");
    g.appendChild(svgRect(0, 0, width, 44, "tip-bg", 6));
    var t1 = svgText(10, 18, "", "tip-title");
    var t2 = svgText(10, 36, "", "tip-value");
    g.appendChild(t1);
    g.appendChild(t2);
    return {
      node: g,
      show: function (x, y, title, value) {
        t1.textContent = title;
        t2.textContent = value;
        var tx = x > viewW - (width + 28) ? x - 12 - width : x + 12;
        var ty = y - 52 < 0 ? y + 12 : y - 52;
        g.setAttribute("transform", "translate(" + n1(tx) + " " + n1(ty) + ")");
        g.setAttribute("class", "tip");
      },
      hide: function () { g.setAttribute("class", "tip is-hidden"); }
    };
  }

  /* ------------------------------------------------------------------ */
  /* Biểu đồ đường / vùng (Req 7, 11.3)                                   */
  /* ------------------------------------------------------------------ */

  /* series: [[date_key, value], ...]; opts: {label, area, key}. */
  function lineChart(series, opts) {
    var n = series.length;
    if (!n) { return emptyBox(); }
    var W = 960, H = 280, L = 64, R = 16, T = 16, B = 32;
    var pw = W - L - R, ph = H - T - B;
    var values = series.map(function (p) { return p[1]; });
    var ticks = Core.niceTicks(maxPositive(values), 4);
    var yMax = lastOf(ticks) > 0 ? lastOf(ticks) : 1;
    var s = svgRoot(W, H, opts.label);
    s.setAttribute("tabindex", "0");
    function xAt(i) { return L + (n === 1 ? pw / 2 : i * pw / (n - 1)); }
    function yAt(v) {
      var x = typeof v === "number" && isFinite(v) ? Math.max(v, 0) : 0;
      return T + ph - (x / yMax) * ph;
    }
    ticks.forEach(function (t) {
      var y = yAt(t);
      s.appendChild(svgLine(L, y, L + pw, y, "grid"));
      s.appendChild(svgText(L - 8, y + 4, fmt(t), "tick", "end"));
    });
    s.appendChild(svgLine(L, T + ph, L + pw, T + ph, "axis"));
    var idx = Core.tickIndices(n, 6);
    idx.forEach(function (i, j) {
      var anchor = n > 1 && j === 0 ? "start" : (n > 1 && i === n - 1 ? "end" : "middle");
      s.appendChild(svgText(xAt(i), H - 10, keyDayMonth(series[i][0]), "tick", anchor));
    });
    var pts = [];
    for (var i = 0; i < n; i++) { pts.push(n1(xAt(i)) + "," + n1(yAt(values[i]))); }
    if (opts.area) {
      var area = svgEl("polygon", "area");
      area.setAttribute("points", pts.join(" ") + " " + n1(xAt(n - 1)) + "," + n1(T + ph) + " " +
        n1(xAt(0)) + "," + n1(T + ph));
      s.appendChild(area);
    }
    var poly = svgEl("polyline", "line");
    poly.setAttribute("points", pts.join(" "));
    s.appendChild(poly);
    if (n <= 60) {
      for (var j = 0; j < n; j++) { s.appendChild(svgCircle(xAt(j), yAt(values[j]), 3, "dot")); }
    }
    var hit = svgRect(L, T, pw, ph, "hit");
    s.appendChild(hit);
    var dot = svgCircle(xAt(0), yAt(values[0]), 5, "focus-dot is-hidden");
    dot.setAttribute("aria-hidden", "true");
    s.appendChild(dot);
    var tip = makeTip(168, W);
    s.appendChild(tip.node);

    var cur = -1;
    function showAt(i) {
      cur = Math.min(Math.max(i, 0), n - 1);
      state.focusIdx[opts.key] = cur;
      var x = xAt(cur), y = yAt(values[cur]);
      dot.setAttribute("cx", n1(x));
      dot.setAttribute("cy", n1(y));
      dot.setAttribute("class", "focus-dot");
      tip.show(x, y, keyFull(series[cur][0]), fmt(values[cur]));
    }
    function hide() {
      dot.setAttribute("class", "focus-dot is-hidden");
      tip.hide();
    }
    hit.addEventListener("mousemove", function (ev) {
      var box = s.getBoundingClientRect();
      if (!box || !(box.width > 0)) { return; }
      var vx = (ev.clientX - box.left) / box.width * W;
      showAt(n === 1 ? 0 : Math.round((vx - L) / pw * (n - 1)));
    });
    hit.addEventListener("mouseleave", hide);
    s.addEventListener("blur", hide);
    s.addEventListener("keydown", function (ev) {
      var k = ev.key;
      if (k === "ArrowRight") { showAt(cur < 0 ? 0 : cur + 1); }
      else if (k === "ArrowLeft") { showAt(cur < 0 ? n - 1 : cur - 1); }
      else if (k === "Home") { showAt(0); }
      else if (k === "End") { showAt(n - 1); }
      else { return; }
      ev.preventDefault();
    });
    return s;
  }

  /* ------------------------------------------------------------------ */
  /* Donut nhóm hàng hóa (Req 8). slices: [[group_idx, exec_qty, ...], ...] */
  /* ------------------------------------------------------------------ */

  /* Tỷ trọng là số không âm: bỏ một dấu "+" đầu của fmtPercent (dòng phụ KPI giữ dấu). */
  function sharePercent(x) {
    var t = Core.fmtPercent(x);
    return t.charAt(0) === "+" ? t.slice(1) : t;
  }

  function donutChart(slices) {
    var values = slices.map(function (sl) { return sl[1]; });
    var total = 0;
    values.forEach(function (v) { if (typeof v === "number" && v > 0) { total += v; } });
    if (!slices.length || !(total > 0)) { return emptyBox(); }
    var pct = Core.shares(values);
    var box = el("div", "donut-box");
    var cx = 120, cy = 120, r = 88;
    var circ = 2 * Math.PI * r;
    var s = svgRoot(240, 240, LBL_DONUT);
    s.appendChild(svgCircle(cx, cy, r, "donut-bg"));
    var offset = 0;
    var ul = el("ul", "legend");
    slices.forEach(function (sl, i) {
      var v = typeof sl[1] === "number" && sl[1] > 0 ? sl[1] : 0;
      var len = v / total * circ;
      var cls = "c" + (i % 8);
      var name = groupLabel(sl[0]);
      var share = sharePercent(pct[i]);
      if (len > 0) {
        var c = svgCircle(cx, cy, r, "slice " + cls);
        c.setAttribute("stroke-dasharray", n1(len) + " " + n1(Math.max(circ - len, 0)));
        c.setAttribute("stroke-dashoffset", n1(-offset));
        c.setAttribute("transform", "rotate(-90 " + cx + " " + cy + ")");
        svgTitle(c, name + ": " + fmt(sl[1]) + " (" + share + ")");
        s.appendChild(c);
      }
      offset += len;
      var li = el("li");
      var sw = el("span", "swatch " + cls);
      sw.setAttribute("aria-hidden", "true");
      li.appendChild(sw);
      li.appendChild(el("span", null, name));
      li.appendChild(el("span", "num", fmt(sl[1])));
      li.appendChild(el("span", "pct", share));
      ul.appendChild(li);
    });
    s.appendChild(svgText(cx, cy + 4, fmt(total), "donut-total", "middle"));
    s.appendChild(svgText(cx, cy + 24, "Tổng", "donut-label", "middle"));
    box.appendChild(s);
    box.appendChild(ul);
    return box;
  }

  /* ------------------------------------------------------------------ */
  /* Top 10 thanh ngang kèm Mua/Bán (Req 9). rows: dòng memberRows          */
  /* ------------------------------------------------------------------ */

  function top10Chart(rows) {
    if (!rows.length) { return emptyBox(); }
    var W = 960, L = 180, R = 110, T = 8, rowH = 44;
    var H = 16 + rows.length * rowH;
    var pw = W - L - R;
    var max = maxPositive(rows.map(function (x) { return x.exec_qty; }));
    if (!(max > 0)) { max = 1; }
    var s = svgRoot(W, H, LBL_TOP10);
    rows.forEach(function (x, i) {
      var y0 = T + i * rowH;
      var code = memberCode(x.idx);
      var name = memberName(x.idx);
      var lab = svgText(L - 8, y0 + 14, String(x.rank) + ". " + code, "tick", "end");
      svgTitle(lab, name ? code + " \u2013 " + name : code);
      s.appendChild(lab);
      var ev = typeof x.exec_qty === "number" && x.exec_qty > 0 ? x.exec_qty : 0;
      var w = ev / max * pw;
      var bar = svgRect(L, y0 + 2, w, 14, "bar-exec", 3);
      svgTitle(bar, code + " \u2013 Khối lượng khớp lệnh: " + fmt(x.exec_qty));
      s.appendChild(bar);
      s.appendChild(svgText(L + w + 6, y0 + 13, fmt(x.exec_qty), "bar-value", "start"));
      var sh = Core.shares([x.buy, x.sell]);
      if (sh[0] === null) {
        s.appendChild(svgRect(L, y0 + 20, w, 6, "bar-none", 3));
      } else {
        var bw = sh[0] * w;
        var rb = svgRect(L, y0 + 20, bw, 6, "bar-buy", 3);
        svgTitle(rb, code + " \u2013 " + sideLabel(0) + ": " + fmt(x.buy));
        s.appendChild(rb);
        var rs = svgRect(L + bw, y0 + 20, w - bw, 6, "bar-sell", 3);
        svgTitle(rs, code + " \u2013 " + sideLabel(1) + ": " + fmt(x.sell));
        s.appendChild(rs);
      }
    });
    var wrap = el("div");
    wrap.appendChild(s);
    wrap.appendChild(legend([["bar-exec", "Khối lượng khớp lệnh"], ["bar-buy", sideLabel(0)], ["bar-sell", sideLabel(1)]]));
    if (hasWarning("SIDE_LABELS_FALLBACK")) {
      wrap.appendChild(el("p", "note", "Không xác định được mã Mua/Bán; nhãn dùng tên cột."));
    }
    return wrap;
  }

  /* ------------------------------------------------------------------ */
  /* Phân tán Số lệnh so với Số lệnh khớp (Req 10)                         */
  /* points: [[idx, order_count, executed], ...]                         */
  /* ------------------------------------------------------------------ */

  function scatterChart(points) {
    if (!points.length) { return emptyBox(); }
    var W = 960, H = 320, L = 64, R = 16, T = 16, B = 44;
    var pw = W - L - R, ph = H - T - B;
    var xTicks = Core.niceTicks(maxPositive(points.map(function (p) { return p[1]; })), 5);
    var yTicks = Core.niceTicks(maxPositive(points.map(function (p) { return p[2]; })), 4);
    var xMax = lastOf(xTicks) > 0 ? lastOf(xTicks) : 1;
    var yMax = lastOf(yTicks) > 0 ? lastOf(yTicks) : 1;
    function pos(v) { return typeof v === "number" && isFinite(v) ? Math.max(v, 0) : 0; }
    function xAt(v) { return L + pos(v) / xMax * pw; }
    function yAt(v) { return T + ph - pos(v) / yMax * ph; }
    var s = svgRoot(W, H, LBL_SCATTER);
    yTicks.forEach(function (t) {
      s.appendChild(svgLine(L, yAt(t), L + pw, yAt(t), "grid"));
      s.appendChild(svgText(L - 8, yAt(t) + 4, fmt(t), "tick", "end"));
    });
    xTicks.forEach(function (t, i) {
      s.appendChild(svgLine(xAt(t), T, xAt(t), T + ph, "grid"));
      var anchor = i === xTicks.length - 1 ? "end" : "middle";
      s.appendChild(svgText(xAt(t), T + ph + 16, fmt(t), "tick", anchor));
    });
    s.appendChild(svgLine(L, T + ph, L + pw, T + ph, "axis"));
    s.appendChild(svgLine(L, T, L, T + ph, "axis"));
    s.appendChild(svgText(L + pw / 2, H - 6, "Số lệnh", "axis-label", "middle"));
    var yl = svgText(0, 0, "Số lệnh khớp", "axis-label", "middle");
    yl.setAttribute("transform", "translate(14 " + n1(T + ph / 2) + ") rotate(-90)");
    s.appendChild(yl);
    var d = Math.min(xMax, yMax);
    s.appendChild(svgLine(xAt(0), yAt(0), xAt(d), yAt(d), "diag"));
    var tip = makeTip(260, W);
    points.forEach(function (p) {
      var x = xAt(p[1]), y = yAt(p[2]);
      var c = svgCircle(x, y, 4, memberUnknown(p[0]) ? "pt unknown" : "pt");
      c.setAttribute("tabindex", "0");
      var code = memberCode(p[0]);
      var value = "Số lệnh " + fmt(p[1]) + " \u00B7 Số lệnh khớp " + fmt(p[2]);
      function show() { tip.show(x, y, code, value); }
      c.addEventListener("mouseenter", show);
      c.addEventListener("focus", show);
      c.addEventListener("mouseleave", tip.hide);
      c.addEventListener("blur", tip.hide);
      s.appendChild(c);
    });
    s.appendChild(tip.node);
    return s;
  }

  /* ------------------------------------------------------------------ */
  /* Bảng: sắp xếp và Xuất CSV (Req 12)                                   */
  /* ------------------------------------------------------------------ */

  function downloadCsv(name, text) {
    var blob = new Blob([text], { type: "text/csv;charset=utf-8" });
    var link = URL.createObjectURL.call(URL, blob);
    var a = document.createElement("a");
    a.href = link;
    a.download = name;
    a.hidden = true;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL.call(URL, link); }, 0);
  }

  function cellText(col, v) {
    if (col.fmt) { return col.fmt(v); }
    if (typeof v === "number") { return fmt(v); }
    return v === null || v === undefined ? NULL_TEXT : String(v);
  }

  /* columns: [{label, num, fmt, cls(row)}], rows: mảng giá trị thô (số, chuỗi, null). */
  function dataTable(id, columns, rows, csvBase) {
    var wrap = el("div", "table-wrap");
    if (!rows.length) {
      wrap.appendChild(emptyBox());
      return wrap;
    }
    function render() {
      clear(wrap);
      var sort = state.sort[id] || null;
      var shown = sort ? Core.sortRows(rows, sort.col, sort.desc) : rows;
      var bar = el("div", "table-bar");
      bar.appendChild(el("span", "count-chip", fmt(shown.length) + " dòng"));
      var btn = el("button", "btn btn-secondary", "Xuất CSV");
      btn.setAttribute("type", "button");
      btn.addEventListener("click", function () {
        var headers = columns.map(function (c) { return c.label; });
        downloadCsv(csvName(csvBase), Core.toCsv(headers, shown));
      });
      bar.appendChild(btn);
      wrap.appendChild(bar);

      var scroll = el("div", "table-scroll");
      var table = el("table");
      var thead = el("thead");
      var hr = el("tr");
      columns.forEach(function (c, ci) {
        var th = el("th", c.num ? "num" : null);
        var hb = el("button", "sort", c.label);
        hb.setAttribute("type", "button");
        if (sort && sort.col === ci) {
          th.setAttribute("aria-sort", sort.desc ? "descending" : "ascending");
          var ind = el("span", "sort-ind", sort.desc ? "\u25BC" : "\u25B2");
          ind.setAttribute("aria-hidden", "true");
          hb.appendChild(ind);
        }
        hb.addEventListener("click", function () {
          var cur = state.sort[id];
          state.sort[id] = (cur && cur.col === ci) ? { col: ci, desc: !cur.desc } : { col: ci, desc: false };
          render();
        });
        th.appendChild(hb);
        hr.appendChild(th);
      });
      thead.appendChild(hr);
      table.appendChild(thead);
      var tbody = el("tbody");
      var frag = document.createDocumentFragment();
      for (var i = 0; i < shown.length; i++) {
        var tr = el("tr");
        var row = shown[i];
        for (var k = 0; k < columns.length; k++) {
          var col = columns[k];
          var cls = col.num ? "num" : "";
          var extra = col.cls ? col.cls(row) : null;
          if (extra) { cls = cls ? cls + " " + extra : extra; }
          tr.appendChild(el("td", cls || null, cellText(col, row[k])));
        }
        frag.appendChild(tr);
      }
      tbody.appendChild(frag);
      table.appendChild(tbody);
      scroll.appendChild(table);
      wrap.appendChild(scroll);
    }
    render();
    return wrap;
  }

  /* ------------------------------------------------------------------ */
  /* Tab Tổng quan thị trường (Req 6, 7, 8)                               */
  /* ------------------------------------------------------------------ */

  function kpiCard(label, value, deltaText, deltaCls) {
    var c = el("div", "kpi");
    c.appendChild(el("div", "kpi-label", label));
    c.appendChild(el("div", "kpi-value", value));
    c.appendChild(el("div", "kpi-delta " + deltaCls, deltaText));
    return c;
  }

  function renderKpis() {
    var box = el("div", "kpis");
    if (isAll() && data.all && data.all.cards) {
      var cards = data.all.cards;
      KPI_DEFS.forEach(function (d) {
        var v = cards[d[2]];
        box.appendChild(kpiCard(d[0], v === null || v === undefined ? NULL_TEXT : v, TXT_ALL_DATA, "delta-neutral"));
      });
      return box;
    }
    var cur = Core.overview(data.days, state.range);
    var pr = Core.prevRange(state.range);
    var prev = pr === null ? null : Core.overview(data.days, pr);
    KPI_DEFS.forEach(function (d, i) {
      var p = prev === null ? null : Core.pctChange(cur[d[1]], prev[d[1]]);
      var text, cls;
      if (p === null) {
        text = TXT_NO_PREV;
        cls = "delta-neutral";
      } else {
        text = (p > 0 ? "\u25B2 " : (p < 0 ? "\u25BC " : "")) + TXT_VS_PREV + Core.fmtPercent(p);
        cls = i === KPI_DEFS.length - 1 || p === 0 ? "delta-neutral" : (p > 0 ? "delta-up" : "delta-down");
      }
      box.appendChild(kpiCard(d[0], fmt(cur[d[1]]), text, cls));
    });
    return box;
  }

  function renderOverview(body) {
    var r = state.range;
    body.appendChild(renderKpis());
    var grid = el("div", "grid");
    var line = card(LBL_DAILY, "span-12", "Theo ngày lịch");
    line.appendChild(lineChart(Core.dailySeries(data.days, r), { label: LBL_DAILY, area: true, key: "daily" }));
    grid.appendChild(line);

    var slices;
    if (isAll() && data.all && Array.isArray(data.all.groups)) {
      slices = data.all.groups.filter(function (g) {
        return state.groups === null || state.groups.indexOf(g[0]) >= 0;
      });
    } else {
      slices = Core.groupSlices(data.group_days, data.groups, r, state.groups);
    }
    var donut = card("Phân bổ theo nhóm hàng hóa", "span-5", "Khối lượng khớp lệnh");
    donut.appendChild(donutChart(slices));
    grid.appendChild(donut);

    var tcard = card("Bảng nhóm hàng hóa", "span-7");
    var rows = slices.map(function (sl) { return [groupLabel(sl[0]), sl[1], sl[2], sl[3]]; });
    tcard.appendChild(dataTable("groups", [
      { label: "Nhóm hàng hóa" },
      { label: "Khối lượng khớp lệnh", num: true },
      { label: "Số lệnh", num: true },
      { label: "Số lệnh khớp", num: true }
    ], rows, "tong_quan_nhom"));
    grid.appendChild(tcard);
    body.appendChild(grid);
  }

  /* ------------------------------------------------------------------ */
  /* Tab Phân tích thành viên (Req 9, 10)                                 */
  /* ------------------------------------------------------------------ */

  function allMemberRows() {
    var src = (data.all && Array.isArray(data.all.members)) ? data.all.members : [];
    return src.map(function (m) {
      return {
        rank: m[0], idx: m[1], exec_qty: m[2], share: m[3],
        order_count: m[4], executed: m[5], buy: m[6], sell: m[7]
      };
    });
  }

  function renderMembers(body) {
    var full, shown;
    if (isAll() && data.all && Array.isArray(data.all.members)) {
      full = allMemberRows();
      shown = full.filter(function (x) { return memberSearchable(x.idx); });
    } else {
      full = Core.memberRows(data.member_days, data.members, state.range, "");
      shown = state.search.trim() ? Core.memberRows(data.member_days, data.members, state.range, state.search) : full;
    }
    var grid = el("div", "grid");
    var top = card(LBL_TOP10, "span-7-xl");
    top.appendChild(top10Chart(Core.top10(full)));
    grid.appendChild(top);

    var sc = card("Số lệnh so với Số lệnh khớp", "span-5-xl", "Đường nét đứt: Số lệnh khớp = Số lệnh");
    sc.appendChild(scatterChart(Core.scatter(shown)));
    grid.appendChild(sc);

    var tbl = card("Bảng thành viên", "span-12");
    var rows = shown.map(function (x) {
      return [x.rank, memberCode(x.idx), memberName(x.idx), x.order_count, x.executed,
        x.exec_qty, x.share, x.buy, x.sell];
    });
    tbl.appendChild(dataTable("members", [
      { label: "Hạng", num: true },
      { label: "Mã thành viên" },
      { label: "Tên thành viên" },
      { label: "Số lệnh", num: true },
      { label: "Số lệnh khớp", num: true },
      { label: "Khối lượng khớp lệnh", num: true },
      { label: "Thị phần", num: true },
      { label: sideLabel(0), num: true },
      { label: sideLabel(1), num: true }
    ], rows, "thanh_vien"));
    grid.appendChild(tbl);
    body.appendChild(grid);
  }

  /* ------------------------------------------------------------------ */
  /* Tab Chi tiết hợp đồng (Req 11)                                       */
  /* ------------------------------------------------------------------ */

  function dirClass(row) {
    var d = row[8];
    return d === "up" || d === "down" ? d : null;
  }

  function renderContracts(body) {
    var grid = el("div", "grid");
    if (state.contract === null) {
      var note = card("Giá đóng cửa", "span-12");
      note.appendChild(el("p", "note", TXT_PICK_CONTRACT));
      grid.appendChild(note);
    } else {
      var pc = card("Giá đóng cửa", "span-12", contractCode(state.contract));
      pc.appendChild(lineChart(Core.closeSeries(data.ohlc, state.range, state.contract),
        { label: LBL_CLOSE, area: false, key: "close" }));
      grid.appendChild(pc);
    }
    var list = Core.ohlcRows(data.ohlc, data.contracts, state.range, state.contract, state.commodity);
    var rows = list.map(function (o) {
      var c = data.contracts[o[1]] || [];
      return [dayLabel(o[0]), contractCode(o[1]), c[2] === undefined ? null : c[2],
        c[3] === undefined ? null : c[3], o[2], o[3], o[4], o[5], Core.ohlcDirection(o[2], o[5]), o[6], o[7]];
    });
    var tbl = card("Giá OHLC theo hợp đồng và ngày", "span-12");
    tbl.appendChild(dataTable("ohlc", [
      { label: "Ngày" },
      { label: "Mã hợp đồng" },
      { label: "Tên hợp đồng" },
      { label: "Mã hàng hóa" },
      { label: "Giá mở cửa", num: true },
      { label: "Giá cao nhất", num: true },
      { label: "Giá thấp nhất", num: true },
      { label: "Giá đóng cửa", num: true, cls: dirClass },
      { label: "Chiều", fmt: function (v) { return DIR_TEXT[v] || NULL_TEXT; }, cls: dirClass },
      { label: "Khối lượng khớp", num: true },
      { label: "Số dòng khớp", num: true }
    ], rows, "hop_dong_ohlc"));
    grid.appendChild(tbl);
    body.appendChild(grid);
  }

  /* ------------------------------------------------------------------ */
  /* Context_Controls theo tab (Req 4.4-4.6, U4)                          */
  /* ------------------------------------------------------------------ */

  function option(value, text, selected) {
    var o = el("option", null, text);
    o.value = value;
    if (selected) { o.selected = true; }
    return o;
  }

  function buildOverviewControls(box) {
    var chips = el("div", "chips");
    if (!data.groups.length) {
      chips.appendChild(el("span", "muted", TXT_EMPTY));
    }
    data.groups.forEach(function (g, gi) {
      var on = state.groups === null || state.groups.indexOf(gi) >= 0;
      var b = el("button", "chip-toggle", groupLabel(gi));
      b.setAttribute("type", "button");
      b.setAttribute("aria-pressed", on ? "true" : "false");
      b.addEventListener("click", function () {
        var sel = state.groups === null ? data.groups.map(function (x, i) { return i; }) : state.groups.slice();
        var pos = sel.indexOf(gi);
        if (pos >= 0) { sel.splice(pos, 1); } else { sel.push(gi); }
        sel.sort(function (a, c) { return a - c; });
        state.groups = sel.length === data.groups.length ? null : sel;
        b.setAttribute("aria-pressed", pos >= 0 ? "false" : "true");
        state.dirty.overview = true;
        if (state.active === "overview") { renderBody("overview"); }
        updateSummary();
      });
      chips.appendChild(b);
    });
    box.appendChild(chips);
    box.appendChild(el("p", "note", TXT_GROUP_NOTE));
  }

  function buildMembersControls(box) {
    var lab = el("label", "search-field");
    lab.appendChild(el("span", "field-label", "Tìm thành viên"));
    var input = el("input");
    input.setAttribute("type", "search");
    input.setAttribute("aria-label", "Tìm thành viên theo mã hoặc tên");
    input.value = state.search;
    input.addEventListener("input", function () {
      if (searchTimer !== null) { clearTimeout(searchTimer); }
      searchTimer = setTimeout(function () {
        searchTimer = null;
        state.search = input.value;
        state.dirty.members = true;
        if (state.active === "members") { renderBody("members"); }
        updateSummary();
      }, 200);
    });
    lab.appendChild(input);
    box.appendChild(lab);
  }

  function buildContractsControls(box) {
    var lc = el("label", "field");
    lc.appendChild(el("span", "field-label", "Hợp đồng"));
    var sc = el("select");
    sc.appendChild(option("", "Tất cả hợp đồng", state.contract === null));
    data.contracts.forEach(function (c, ci) {
      var name = c && c[2] ? " \u2013 " + c[2] : "";
      sc.appendChild(option(String(ci), contractCode(ci) + name, state.contract === ci));
    });
    sc.addEventListener("change", function () {
      state.contract = sc.value === "" ? null : Number(sc.value);
      state.dirty.contracts = true;
      if (state.active === "contracts") { renderBody("contracts"); }
      updateSummary();
    });
    lc.appendChild(sc);
    box.appendChild(lc);

    var codes = commodityCodes();
    var lm = el("label", "field");
    lm.appendChild(el("span", "field-label", "Mã hàng hóa"));
    var sm = el("select");
    sm.appendChild(option("", "Tất cả mã hàng hóa", state.commodity === null));
    codes.forEach(function (code, i) {
      sm.appendChild(option(String(i), code, state.commodity === code));
    });
    sm.addEventListener("change", function () {
      state.commodity = sm.value === "" ? null : codes[Number(sm.value)];
      state.dirty.contracts = true;
      if (state.active === "contracts") { renderBody("contracts"); }
      updateSummary();
    });
    lm.appendChild(sm);
    box.appendChild(lm);
  }

  var BUILDERS = {
    overview: [buildOverviewControls, renderOverview],
    members: [buildMembersControls, renderMembers],
    contracts: [buildContractsControls, renderContracts]
  };

  function buildContext(name) {
    clear(ctl.context);
    BUILDERS[name][0](ctl.context);
  }

  /* ------------------------------------------------------------------ */
  /* Filter_Summary (Req 4.8)                                             */
  /* ------------------------------------------------------------------ */

  function updateSummary() {
    var parts = [rangeText()];
    if (state.groups !== null) {
      parts.push("Nhóm: " + state.groups.length + "/" + data.groups.length);
    }
    if (state.search.trim()) {
      parts.push("Tìm: \u201C" + state.search + "\u201D");
    }
    if (state.contract !== null) {
      parts.push("Hợp đồng: " + contractCode(state.contract));
    }
    if (state.commodity !== null) {
      parts.push("Mã hàng hóa: " + state.commodity);
    }
    ctl.summary.textContent = parts.join(" \u00B7 ");
  }

  /* ------------------------------------------------------------------ */
  /* Tab: dựng lười và đánh dấu bẩn, mẫu WAI-ARIA (Req 5)                 */
  /* ------------------------------------------------------------------ */

  function renderBody(name) {
    var body = state.bodies[name];
    if (!body) { return; }
    clear(body);
    if (isInvalid(state.range)) {
      body.appendChild(emptyBox(TXT_INVALID, "invalid"));
    } else {
      BUILDERS[name][1](body);
    }
    state.dirty[name] = false;
  }

  function ensureTab(name) {
    var panel = byId(TAB_IDS[TAB_NAMES.indexOf(name)]);
    if (!state.built[name]) {
      state.bodies[name] = panel;
      state.built[name] = true;
      state.dirty[name] = true;
    }
    if (state.dirty[name]) { renderBody(name); }
  }

  function showTab(name) {
    state.active = name;
    TAB_NAMES.forEach(function (n, i) {
      var on = n === name;
      byId(TAB_IDS[i]).hidden = !on;
      var b = ctl.tabs[i];
      if (b) {
        b.setAttribute("aria-selected", on ? "true" : "false");
        b.setAttribute("tabindex", on ? "0" : "-1");
      }
    });
    buildContext(name);
    ensureTab(name);
  }

  function setupTabs() {
    var list = byId("tabs").getElementsByTagName("button");
    ctl.tabs = [];
    for (var i = 0; i < list.length && ctl.tabs.length < TAB_NAMES.length; i++) { ctl.tabs.push(list[i]); }
    ctl.tabs.forEach(function (b, i) {
      b.addEventListener("click", function () { showTab(TAB_NAMES[i]); });
      b.addEventListener("keydown", function (ev) {
        var count = ctl.tabs.length;
        var j;
        if (ev.key === "ArrowRight") { j = (i + 1) % count; }
        else if (ev.key === "ArrowLeft") { j = (i + count - 1) % count; }
        else if (ev.key === "Home") { j = 0; }
        else if (ev.key === "End") { j = count - 1; }
        else { return; }
        ev.preventDefault();
        showTab(TAB_NAMES[j]);
        ctl.tabs[j].focus();
      });
    });
  }

  function filtersChanged() {
    state.range = computeRange();
    TAB_NAMES.forEach(function (n) { state.dirty[n] = true; });
    ensureTab(state.active);
    updateSummary();
  }

  /* ------------------------------------------------------------------ */
  /* Bộ lọc ngày, Áp dụng, Đặt lại (Req 4.7, 4.9)                         */
  /* ------------------------------------------------------------------ */

  function defaultPreset() {
    var a = data.anchor_date_key;
    return a === null || a === undefined || a === -1 ? "all" : "30";
  }

  function presetValue() {
    for (var i = 0; i < ctl.presets.length; i++) {
      if (ctl.presets[i].checked) { return ctl.presets[i].value; }
    }
    return "";
  }

  function setPresetControl(value) {
    ctl.presets.forEach(function (p) { p.checked = p.value === value; });
  }

  function syncDateInputs() {
    var r = state.range;
    ctl.start.value = isInvalid(r) ? "" : (keyIso(r.lo) || "");
    ctl.end.value = isInvalid(r) ? "" : (keyIso(r.hi) || "");
  }

  function applyCustom(ev) {
    if (ev) { ev.preventDefault(); }
    var s = ctl.start.value || "";
    var e = ctl.end.value || "";
    if (!s && !e) {
      state.preset = presetValue() || defaultPreset();
      setPresetControl(state.preset);
    } else {
      state.preset = "custom";
      state.start = s;
      state.end = e;
      setPresetControl("custom");
    }
    filtersChanged();
  }

  function resetState() {
    if (searchTimer !== null) { clearTimeout(searchTimer); searchTimer = null; }
    state.preset = defaultPreset();
    state.start = "";
    state.end = "";
    state.groups = null;
    state.search = "";
    state.contract = null;
    state.commodity = null;
    state.sort = {};
    state.focusIdx = {};
    setPresetControl(state.preset);
    state.range = computeRange();
    syncDateInputs();
    buildContext(state.active);
    filtersChanged();
  }

  function setupFilters() {
    var form = byId("filters");
    var inputs = byId("f-preset").getElementsByTagName("input");
    ctl.presets = [];
    for (var i = 0; i < inputs.length; i++) {
      if (inputs[i].name === "preset") { ctl.presets.push(inputs[i]); }
    }
    ctl.start = byId("f-start");
    ctl.end = byId("f-end");
    ctl.apply = byId("f-apply");
    ctl.reset = byId("f-reset");
    ctl.context = byId("f-context");
    ctl.summary = byId("f-summary");
    form.addEventListener("submit", applyCustom);
    ctl.apply.addEventListener("click", applyCustom);
    ctl.reset.addEventListener("click", function (ev) {
      if (ev) { ev.preventDefault(); }
      resetState();
    });
    form.addEventListener("change", function (ev) {
      var t = ev.target;
      if (!t || t.name !== "preset") { return; }
      var v = t.checked && typeof t.value === "string" && t.value ? t.value : presetValue();
      if (!v) { return; }
      setPresetControl(v);
      state.preset = v;
      state.start = "";
      state.end = "";
      filtersChanged();
      syncDateInputs();
    });
    state.preset = defaultPreset();
    setPresetControl(state.preset);
    state.range = computeRange();
    syncDateInputs();
  }

  /* ------------------------------------------------------------------ */
  /* Header, Env_Badge và banner (Req 3, 13)                              */
  /* ------------------------------------------------------------------ */

  function setText(id, text) {
    var node = byId(id);
    if (node) { node.textContent = text; }
  }

  function banner(container, cls, text) {
    container.appendChild(el("p", "banner " + cls, text));
  }

  function renderEnv() {
    var slot = byId("hdr-env");
    var env = data.environment;
    if (typeof env !== "string" || env === "") {
      slot.textContent = "";
      slot.setAttribute("class", "env-badge");
      return;
    }
    var low = env.toLowerCase();
    var kind = low === "dev" || low === "stg" || low === "uat" ? low : "other";
    slot.textContent = Array.from(env).slice(0, 16).join("").toUpperCase();
    slot.setAttribute("class", "env-badge env-" + kind);
  }

  function renderHeader() {
    setText("hdr-anchor", keyIso(data.anchor_date_key) || NULL_TEXT);
    setText("hdr-updated", data.kpi_generated_local || localText(data.kpi_generated_at));
    setText("hdr-generated", data.generated_local || localText(data.generated_at));
    renderEnv();
  }

  function renderBanners() {
    var box = byId("banners");
    clear(box);
    var st = data.status || {};
    var vr = st.view_recon || {};
    var sr = st.source_recon;

    if (sr && sr.state === "OK") {
      banner(box, "info", "Đối soát nguồn lúc " + localText(sr.generated_at) + ": tổng thể " +
        (sr.overall || NULL_TEXT) + "; " + fmt(sr.source_deleted_tables) + " bảng SOURCE_DELETED (" +
        fmt(sr.source_deleted_keys) + " khóa); " + fmt(sr.non_pass_tables) + " bảng không PASS");
    } else {
      banner(box, "info", TXT_NO_SOURCE_RECON);
    }

    if (hasWarning("VIEW_RECON_MISMATCHED")) {
      banner(box, "warn", "Đối soát view Phase 4: " + fmt(vr.mismatched_views) + " view MISMATCHED");
    }
    if (hasWarning("VIEW_RECON_UNAVAILABLE")) {
      banner(box, "warn", "Không đọc được kết quả đối soát view Phase 4");
    }
    if (hasWarning("SOURCE_RECON_ATTENTION") && sr && sr.state === "OK") {
      banner(box, "warn", "Đối soát nguồn lúc " + localText(sr.generated_at) + ": " +
        fmt(sr.source_deleted_tables) + " bảng SOURCE_DELETED (" + fmt(sr.source_deleted_keys) +
        " khóa), " + fmt(sr.non_pass_tables) + " bảng không PASS");
    }
    if (hasWarning("SOURCE_RECON_UNREADABLE")) {
      banner(box, "warn", "Không đọc được kết quả đối soát nguồn");
    }
    if (Array.isArray(data.truncation)) {
      data.truncation.forEach(function (t) {
        var name = DATASET_LABELS[t.dataset] || String(t.dataset);
        banner(box, "warn", "Dữ liệu đã cắt bớt: " + name + " nhúng " + fmt(t.embedded) + "/" +
          fmt(t.total) + " dòng mới nhất");
      });
    }
    if (hasWarning("PRECISION_LIMIT")) {
      banner(box, "warn", "Có số liệu vượt giới hạn hiển thị chính xác; dùng KPI_Results_File để đối chiếu");
    }
  }

  /* ------------------------------------------------------------------ */
  /* Khởi động (U6)                                                        */
  /* ------------------------------------------------------------------ */

  function fail() {
    var box = byId("banners") || document.body;
    clear(box);
    box.appendChild(el("p", "banner error", TXT_DATA_ERROR));
  }

  function shellComplete() {
    for (var i = 0; i < REQUIRED_IDS.length; i++) {
      if (!byId(REQUIRED_IDS[i])) { return false; }
    }
    return byId("tabs").getElementsByTagName("button").length >= TAB_NAMES.length;
  }

  function readData() {
    var node = byId(DATA_BLOCK_ID);
    if (!node) { return null; }
    var parsed = JSON.parse(node.textContent);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) { return null; }
    ["members", "groups", "contracts", "days", "member_days", "group_days", "ohlc", "warnings", "truncation"].forEach(function (k) {
      if (!Array.isArray(parsed[k])) { parsed[k] = []; }
    });
    return parsed;
  }

  function start() {
    Core = typeof DashCore !== "undefined" ? DashCore : null;
    try {
      data = readData();
    } catch (err) {
      data = null;
    }
    if (!Core || !data || !shellComplete()) { fail(); return; }
    renderHeader();
    renderBanners();
    setupFilters();
    setupTabs();
    showTab("overview");
    updateSummary();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
