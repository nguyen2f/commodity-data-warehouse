/*
 * Dashboard_Script phần giao diện (dwh-html-dashboard, design mục 5).
 *
 * Đọc Data_Block, giữ Filter_State, dựng header, banner, bộ lọc, 3 tab, bảng và biểu đồ SVG.
 * Mọi phép tính lọc, tổng hợp, xếp hạng, sắp xếp, định dạng số và CSV gọi DashCore
 * (assets/dashboard_core.js, đặc tả bởi dashboard_model.py).
 *
 * Quy tắc an toàn (Req 2.5, 2.6, 3.4, 3.5; CSP của design D3):
 * - Giá trị dữ liệu chỉ vào DOM qua textContent hoặc setAttribute với tên thuộc tính literal.
 * - Không gán thuộc tính style, không trình xử lý sự kiện nội tuyến; định dạng qua class CSS.
 * - Không dùng chú thích dạng hai dấu gạch chéo: Shell không được chứa chuỗi đó (audit_html).
 *
 * Hợp đồng với Shell (dashboard_html.py):
 * - dd#hdr-anchor, dd#hdr-updated, dd#hdr-generated trong header; div#banners.
 * - form#filters: điều khiển tên "preset" (radio hoặc select) giá trị 7, 30, 90, all;
 *   input type=date tên "start" và "end"; nút #f-apply. Thiếu điều khiển nào thì script tự dựng.
 * - nav#tabs: 3 nút theo thứ tự tab; section#tab-overview, #tab-members, #tab-contracts.
 *
 * Tên thuộc tính dùng với setAttribute: class, viewBox, role, aria-label, aria-selected,
 * aria-sort, type, x, y, x1, y1, x2, y2, cx, cy, r, width, height, points, transform,
 * stroke-dasharray, stroke-dashoffset, text-anchor.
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
  var TAB_IDS = ["tab-overview", "tab-members", "tab-contracts"];
  var TAB_NAMES = ["overview", "members", "contracts"];
  var TAB_LABELS = ["Tổng quan thị trường", "Phân tích thành viên", "Chi tiết hợp đồng"];
  var PRESETS = [["7", "7 ngày"], ["30", "30 ngày"], ["90", "90 ngày"], ["all", "Tất cả"]];
  var DATASET_LABELS = {
    days: "ngày", member_days: "thành viên–ngày", group_days: "nhóm–ngày", ohlc: "OHLC",
    members: "từ điển thành viên", contracts: "từ điển hợp đồng"
  };

  var Core = null;
  var data = null;
  var state = {
    preset: "30", start: "", end: "", range: null,
    groups: null, search: "", contract: null, commodity: null,
    active: "overview", built: {}, dirty: {}, bodies: {}, sort: {}
  };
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

  function emptyNote() { return el("p", "empty", TXT_EMPTY); }

  function section(title) {
    var box = el("div", "panel");
    box.appendChild(el("h3", "panel-title", title));
    return box;
  }

  function pad2(n) { return n < 10 ? "0" + n : String(n); }

  function keyIso(k) {
    if (k === null || k === undefined || k === -1) { return null; }
    var y = Math.floor(k / 10000);
    var m = Math.floor(k / 100) % 100;
    var d = k % 100;
    return String(y) + "-" + pad2(m) + "-" + pad2(d);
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

  function sideLabel(i) {
    var lab = Array.isArray(data.side_labels) ? data.side_labels[i] : null;
    if (!lab) { lab = i === 0 ? "buy_match_qty" : "sell_match_qty"; }
    return hasWarning("SIDE_LABELS_FALLBACK") ? lab : "Khối lượng khớp " + lab;
  }

  /* ------------------------------------------------------------------ */
  /* Khoảng ngày                                                          */
  /* ------------------------------------------------------------------ */

  function isInvalid(r) {
    return r === null || r === undefined || r === "INVALID" || (Core.INVALID !== undefined && r === Core.INVALID);
  }

  function rangeLo(r) { return Array.isArray(r) ? r[0] : r.lo; }
  function rangeHi(r) { return Array.isArray(r) ? r[1] : r.hi; }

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
    return state.preset !== "custom" && !isInvalid(r) && rangeLo(r) == null && rangeHi(r) == null;
  }

  function rangeText() {
    var r = state.range;
    if (isInvalid(r)) { return TXT_INVALID; }
    var lo = rangeLo(r), hi = rangeHi(r);
    if (lo == null && hi == null) { return "Khoảng ngày: tất cả (gồm dòng không xác định ngày)"; }
    return "Khoảng ngày: " + (keyIso(lo) || NULL_TEXT) + " đến " + (keyIso(hi) || NULL_TEXT);
  }

  function csvName(base) {
    var r = state.range;
    var part = "all";
    if (!isInvalid(r)) {
      var lo = rangeLo(r), hi = rangeHi(r);
      if (lo != null || hi != null) {
        part = (lo == null ? "all" : String(lo)) + "-" + (hi == null ? "all" : String(hi));
      }
    }
    return base + "_" + part + ".csv";
  }

  /* ------------------------------------------------------------------ */
  /* Biểu đồ SVG                                                          */
  /* ------------------------------------------------------------------ */

  function n1(x) { return (Math.round(x * 10) / 10).toString(); }

  function svgRoot(w, h, label) {
    var s = document.createElementNS(SVG_NS, "svg");
    s.setAttribute("viewBox", "0 0 " + w + " " + h);
    s.setAttribute("class", "chart");
    s.setAttribute("role", "img");
    s.setAttribute("aria-label", label);
    return s;
  }

  function svgTitle(node, text) {
    var t = document.createElementNS(SVG_NS, "title");
    t.textContent = text;
    node.appendChild(t);
    return node;
  }

  function svgLine(x1, y1, x2, y2, cls) {
    var l = document.createElementNS(SVG_NS, "line");
    l.setAttribute("x1", n1(x1));
    l.setAttribute("y1", n1(y1));
    l.setAttribute("x2", n1(x2));
    l.setAttribute("y2", n1(y2));
    l.setAttribute("class", cls);
    return l;
  }

  function svgText(x, y, text, cls, anchor) {
    var t = document.createElementNS(SVG_NS, "text");
    t.setAttribute("x", n1(x));
    t.setAttribute("y", n1(y));
    t.setAttribute("class", cls);
    if (anchor) { t.setAttribute("text-anchor", anchor); }
    t.textContent = text;
    return t;
  }

  function svgCircle(cx, cy, r, cls) {
    var c = document.createElementNS(SVG_NS, "circle");
    c.setAttribute("cx", n1(cx));
    c.setAttribute("cy", n1(cy));
    c.setAttribute("r", n1(r));
    c.setAttribute("class", cls);
    return c;
  }

  function svgRect(x, y, w, h, cls) {
    var b = document.createElementNS(SVG_NS, "rect");
    b.setAttribute("x", n1(x));
    b.setAttribute("y", n1(y));
    b.setAttribute("width", n1(Math.max(w, 0)));
    b.setAttribute("height", n1(Math.max(h, 0)));
    b.setAttribute("class", cls);
    return b;
  }

  function legend(items) {
    var ul = el("ul", "legend");
    items.forEach(function (it) {
      var li = el("li");
      li.appendChild(el("span", "swatch " + it[0]));
      li.appendChild(el("span", null, it[1]));
      ul.appendChild(li);
    });
    return ul;
  }

  function maxOf(values) {
    var m = 0;
    for (var i = 0; i < values.length; i++) {
      if (typeof values[i] === "number" && isFinite(values[i]) && values[i] > m) { m = values[i]; }
    }
    return m > 0 ? m : 1;
  }

  /* Biểu đồ đường khối lượng khớp theo ngày (Req 6.3). series: [[date_key, value], ...] */
  function lineChart(series) {
    if (!series.length) { return emptyNote(); }
    var W = 720, H = 230, L = 72, R = 14, T = 14, B = 30;
    var pw = W - L - R, ph = H - T - B;
    var values = series.map(function (p) { return p[1]; });
    var max = maxOf(values);
    var n = series.length;
    var s = svgRoot(W, H, "Khối lượng khớp theo ngày");
    function xAt(i) { return L + (n === 1 ? pw / 2 : i * pw / (n - 1)); }
    function yAt(v) { return T + ph - (Math.max(v, 0) / max) * ph; }
    s.appendChild(svgLine(L, T + ph, L + pw, T + ph, "axis"));
    s.appendChild(svgLine(L, T, L, T + ph, "axis"));
    s.appendChild(svgLine(L, T, L + pw, T, "grid"));
    s.appendChild(svgText(L - 6, T + 4, fmt(max), "tick", "end"));
    s.appendChild(svgText(L - 6, T + ph + 4, "0", "tick", "end"));
    s.appendChild(svgText(L, H - 8, dayLabel(series[0][0]), "tick", "start"));
    if (n > 1) { s.appendChild(svgText(L + pw, H - 8, dayLabel(series[n - 1][0]), "tick", "end")); }
    var pts = [];
    for (var i = 0; i < n; i++) { pts.push(n1(xAt(i)) + "," + n1(yAt(series[i][1]))); }
    var poly = document.createElementNS(SVG_NS, "polyline");
    poly.setAttribute("points", pts.join(" "));
    poly.setAttribute("class", "line");
    s.appendChild(poly);
    var radius = n > 120 ? 1.6 : 3;
    for (var j = 0; j < n; j++) {
      var dot = svgCircle(xAt(j), yAt(series[j][1]), radius, "dot");
      svgTitle(dot, dayLabel(series[j][0]) + ": " + fmt(series[j][1]));
      s.appendChild(dot);
    }
    return s;
  }

  /* Donut phân bổ exec_qty theo nhóm (Req 6.4). slices: [[group_idx, exec_qty, ...], ...] */
  function donutChart(slices) {
    var total = 0;
    slices.forEach(function (sl) { if (sl[1] > 0) { total += sl[1]; } });
    if (!slices.length || !(total > 0)) { return emptyNote(); }
    var box = el("div", "donut-box");
    var size = 220, cx = 110, cy = 110, r = 72;
    var circ = 2 * Math.PI * r;
    var s = svgRoot(size, size, "Phân bổ khối lượng khớp lệnh theo nhóm hàng hóa");
    s.appendChild(svgCircle(cx, cy, r, "donut-bg"));
    var offset = 0;
    var items = [];
    slices.forEach(function (sl, i) {
      var v = sl[1] > 0 ? sl[1] : 0;
      var len = v / total * circ;
      var cls = "s" + (i % 10);
      var c = svgCircle(cx, cy, r, "slice " + cls);
      c.setAttribute("stroke-dasharray", n1(len) + " " + n1(circ - len));
      c.setAttribute("stroke-dashoffset", n1(-offset));
      c.setAttribute("transform", "rotate(-90 " + cx + " " + cy + ")");
      var pct = Core.fmtNumber(Core.round6(v / total) * 100);
      svgTitle(c, groupLabel(sl[0]) + ": " + fmt(sl[1]) + " (" + pct + "%)");
      s.appendChild(c);
      offset += len;
      items.push([cls, groupLabel(sl[0]) + ": " + fmt(sl[1]) + " (" + pct + "%)"]);
    });
    box.appendChild(s);
    box.appendChild(legend(items));
    return box;
  }

  /* Cột ngang Top 10 kèm Mua/Bán (Req 7.1). rows: dòng memberRows */
  function top10Chart(rows) {
    if (!rows.length) { return emptyNote(); }
    var W = 720, L = 130, R = 90, T = 8, rowH = 34;
    var H = T + rows.length * rowH + 6;
    var pw = W - L - R;
    var vals = [];
    rows.forEach(function (x) { vals.push(x.exec_qty, x.buy, x.sell); });
    var max = maxOf(vals);
    var s = svgRoot(W, H, "Top 10 thành viên theo khối lượng khớp lệnh");
    var bars = [["exec_qty", "bar-exec", "Khối lượng khớp lệnh"], ["buy", "bar-buy", sideLabel(0)], ["sell", "bar-sell", sideLabel(1)]];
    rows.forEach(function (x, i) {
      var y0 = T + i * rowH;
      var code = memberCode(x.idx);
      s.appendChild(svgText(L - 8, y0 + 18, String(x.rank) + ". " + code, "tick", "end"));
      bars.forEach(function (b, k) {
        var v = x[b[0]];
        var w = (Math.max(typeof v === "number" ? v : 0, 0) / max) * pw;
        var rect = svgRect(L, y0 + 3 + k * 9, w, 8, b[1]);
        svgTitle(rect, code + " – " + b[2] + ": " + fmt(v));
        s.appendChild(rect);
      });
      s.appendChild(svgText(L + pw + 6, y0 + 14, fmt(x.exec_qty), "tick", "start"));
    });
    var wrap = el("div");
    wrap.appendChild(s);
    wrap.appendChild(legend([["bar-exec", "Khối lượng khớp lệnh"], ["bar-buy", sideLabel(0)], ["bar-sell", sideLabel(1)]]));
    if (hasWarning("SIDE_LABELS_FALLBACK")) {
      wrap.appendChild(el("p", "note", "Không xác định được mã Mua/Bán; nhãn dùng tên cột."));
    }
    return wrap;
  }

  /* Phân tán Số lệnh so với Số lệnh khớp (Req 7.5). points: [[idx, order_count, executed], ...] */
  function scatterChart(points) {
    if (!points.length) { return emptyNote(); }
    var W = 720, H = 260, L = 72, R = 14, T = 14, B = 40;
    var pw = W - L - R, ph = H - T - B;
    var mx = maxOf(points.map(function (p) { return p[1]; }));
    var my = maxOf(points.map(function (p) { return p[2]; }));
    var s = svgRoot(W, H, "Số lệnh so với Số lệnh khớp theo thành viên");
    s.appendChild(svgLine(L, T + ph, L + pw, T + ph, "axis"));
    s.appendChild(svgLine(L, T, L, T + ph, "axis"));
    s.appendChild(svgText(L - 6, T + 4, fmt(my), "tick", "end"));
    s.appendChild(svgText(L - 6, T + ph + 4, "0", "tick", "end"));
    s.appendChild(svgText(L + pw, T + ph + 16, fmt(mx), "tick", "end"));
    s.appendChild(svgText(L + pw / 2, H - 6, "Số lệnh", "axis-label", "middle"));
    s.appendChild(svgText(L + 4, T + 12, "Số lệnh khớp", "axis-label", "start"));
    points.forEach(function (p) {
      var x = L + (Math.max(p[1], 0) / mx) * pw;
      var y = T + ph - (Math.max(p[2], 0) / my) * ph;
      var c = svgCircle(x, y, 4, "pt");
      svgTitle(c, memberCode(p[0]) + ": Số lệnh " + fmt(p[1]) + ", Số lệnh khớp " + fmt(p[2]));
      s.appendChild(c);
    });
    return s;
  }

  /* ------------------------------------------------------------------ */
  /* Bảng: sắp xếp và Xuất CSV (Req 10.1, 10.2, 10.6)                    */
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

  /* columns: [{label, num}], rows: mảng giá trị thô (số, chuỗi, null). */
  function dataTable(id, columns, rows, csvBase) {
    var wrap = el("div", "table-wrap");
    if (!rows.length) {
      wrap.appendChild(emptyNote());
      return wrap;
    }
    function render() {
      clear(wrap);
      var sort = state.sort[id] || null;
      var shown = sort ? Core.sortRows(rows, sort.col, sort.desc) : rows;
      var bar = el("div", "table-bar");
      bar.appendChild(el("span", "count", fmt(shown.length) + " dòng"));
      var btn = el("button", "csv", "Xuất CSV");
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
          hb.appendChild(el("span", "arrow", sort.desc ? " \u25BC" : " \u25B2"));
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
          tr.appendChild(el("td", columns[k].num ? "num" : null, cellText(columns[k], row[k])));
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
  /* Tab Tổng quan thị trường (Req 6)                                     */
  /* ------------------------------------------------------------------ */

  function kpiCard(label, value) {
    var c = el("div", "card");
    c.appendChild(el("div", "card-label", label));
    c.appendChild(el("div", "card-value", value));
    return c;
  }

  function buildOverviewControls(box) {
    var fs = el("fieldset", "groups");
    fs.appendChild(el("legend", null, "Nhóm hàng hóa"));
    if (!data.groups.length) {
      fs.appendChild(el("span", "muted", TXT_EMPTY));
    }
    var boxes = [];
    data.groups.forEach(function (g, gi) {
      var lab = el("label", "chk");
      var cb = el("input");
      cb.setAttribute("type", "checkbox");
      cb.checked = true;
      cb.addEventListener("change", function () {
        var sel = [];
        boxes.forEach(function (b, bi) { if (b.checked) { sel.push(bi); } });
        state.groups = sel.length === boxes.length ? null : sel;
        renderBody("overview");
      });
      boxes.push(cb);
      lab.appendChild(cb);
      lab.appendChild(el("span", null, groupLabel(gi)));
      fs.appendChild(lab);
    });
    box.appendChild(fs);
    box.appendChild(el("p", "note", TXT_GROUP_NOTE));
  }

  function renderOverview(body) {
    var r = state.range;
    var cards = el("div", "cards");
    var c;
    if (isAll() && data.all && data.all.cards) {
      c = data.all.cards;
      cards.appendChild(kpiCard("Tổng khối lượng khớp", c.match_qty));
      cards.appendChild(kpiCard("Số dòng khớp", c.trade_row_count));
      cards.appendChild(kpiCard("Số lệnh", c.order_count));
      cards.appendChild(kpiCard("Số lệnh khớp", c.executed_order_count));
      cards.appendChild(kpiCard("Order-to-Trade Ratio", c.order_to_trade_ratio));
    } else {
      c = Core.overview(data.days, r);
      cards.appendChild(kpiCard("Tổng khối lượng khớp", fmt(c.match_qty)));
      cards.appendChild(kpiCard("Số dòng khớp", fmt(c.trade_row_count)));
      cards.appendChild(kpiCard("Số lệnh", fmt(c.order_count)));
      cards.appendChild(kpiCard("Số lệnh khớp", fmt(c.executed_order_count)));
      cards.appendChild(kpiCard("Order-to-Trade Ratio", fmt(c.ratio)));
    }
    body.appendChild(cards);

    var line = section("Khối lượng khớp theo ngày");
    line.appendChild(lineChart(Core.dailySeries(data.days, r)));
    body.appendChild(line);

    var slices;
    if (isAll() && data.all && Array.isArray(data.all.groups)) {
      slices = data.all.groups.filter(function (g) {
        return state.groups === null || state.groups.indexOf(g[0]) >= 0;
      });
    } else {
      slices = Core.groupSlices(data.group_days, data.groups, r, state.groups);
    }
    var grp = section("Phân bổ khối lượng khớp lệnh theo nhóm hàng hóa");
    grp.appendChild(donutChart(slices));
    var rows = slices.map(function (sl) { return [groupLabel(sl[0]), sl[1], sl[2], sl[3]]; });
    grp.appendChild(dataTable("groups", [
      { label: "Nhóm hàng hóa" },
      { label: "Khối lượng khớp lệnh", num: true },
      { label: "Số lệnh", num: true },
      { label: "Số lệnh khớp", num: true }
    ], rows, "tong_quan_nhom"));
    body.appendChild(grp);
  }

  /* ------------------------------------------------------------------ */
  /* Tab Phân tích thành viên (Req 7)                                     */
  /* ------------------------------------------------------------------ */

  function buildMembersControls(box) {
    var lab = el("label", "search");
    lab.appendChild(el("span", null, "Tìm thành viên (mã hoặc tên): "));
    var input = el("input");
    input.setAttribute("type", "search");
    input.value = state.search;
    input.addEventListener("input", function () {
      if (searchTimer !== null) { clearTimeout(searchTimer); }
      searchTimer = setTimeout(function () {
        searchTimer = null;
        state.search = input.value;
        renderBody("members");
      }, 200);
    });
    lab.appendChild(input);
    box.appendChild(lab);
  }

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

    var top = section("Top 10 thành viên theo khối lượng khớp lệnh");
    top.appendChild(top10Chart(Core.top10(full)));
    body.appendChild(top);

    var sc = section("Số lệnh so với Số lệnh khớp");
    sc.appendChild(scatterChart(Core.scatter(shown)));
    body.appendChild(sc);

    var tbl = section("Bảng thành viên");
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
    body.appendChild(tbl);
  }

  /* ------------------------------------------------------------------ */
  /* Tab Chi tiết hợp đồng (Req 8)                                        */
  /* ------------------------------------------------------------------ */

  function option(value, text, selected) {
    var o = el("option", null, text);
    o.value = value;
    if (selected) { o.selected = true; }
    return o;
  }

  function buildContractsControls(box) {
    var lc = el("label", "pick");
    lc.appendChild(el("span", null, "Hợp đồng: "));
    var sc = el("select");
    sc.appendChild(option("", "Tất cả hợp đồng", state.contract === null));
    data.contracts.forEach(function (c, ci) {
      var name = c[2] ? " – " + c[2] : "";
      sc.appendChild(option(String(ci), contractCode(ci) + name, state.contract === ci));
    });
    sc.addEventListener("change", function () {
      state.contract = sc.value === "" ? null : Number(sc.value);
      renderBody("contracts");
    });
    lc.appendChild(sc);
    box.appendChild(lc);

    var codes = [];
    data.contracts.forEach(function (c) {
      if (c[3] !== null && c[3] !== undefined && codes.indexOf(c[3]) < 0) { codes.push(c[3]); }
    });
    codes.sort(Core.compareUtf16);
    var lm = el("label", "pick");
    lm.appendChild(el("span", null, "Mã hàng hóa: "));
    var sm = el("select");
    sm.appendChild(option("", "Tất cả mã hàng hóa", state.commodity === null));
    codes.forEach(function (code, i) {
      sm.appendChild(option(String(i), code, state.commodity === code));
    });
    sm.addEventListener("change", function () {
      state.commodity = sm.value === "" ? null : codes[Number(sm.value)];
      renderBody("contracts");
    });
    lm.appendChild(sm);
    box.appendChild(lm);
  }

  function renderContracts(body) {
    var list = Core.ohlcRows(data.ohlc, data.contracts, state.range, state.contract, state.commodity);
    var rows = list.map(function (o) {
      var c = data.contracts[o[1]] || [];
      return [dayLabel(o[0]), contractCode(o[1]), c[2] === undefined ? null : c[2],
        c[3] === undefined ? null : c[3], o[2], o[3], o[4], o[5], o[6], o[7]];
    });
    var tbl = section("Giá OHLC theo hợp đồng và ngày");
    tbl.appendChild(dataTable("ohlc", [
      { label: "Ngày" },
      { label: "Mã hợp đồng" },
      { label: "Tên hợp đồng" },
      { label: "Mã hàng hóa" },
      { label: "Giá mở cửa", num: true },
      { label: "Giá cao nhất", num: true },
      { label: "Giá thấp nhất", num: true },
      { label: "Giá đóng cửa", num: true },
      { label: "Khối lượng khớp", num: true },
      { label: "Số dòng khớp", num: true }
    ], rows, "hop_dong_ohlc"));
    body.appendChild(tbl);
  }

  /* ------------------------------------------------------------------ */
  /* Tab: dựng lười và đánh dấu bẩn (D12, Req 9.7, 10.7)                 */
  /* ------------------------------------------------------------------ */

  var BUILDERS = {
    overview: [buildOverviewControls, renderOverview],
    members: [buildMembersControls, renderMembers],
    contracts: [buildContractsControls, renderContracts]
  };

  function renderBody(name) {
    var body = state.bodies[name];
    if (!body) { return; }
    clear(body);
    body.appendChild(el("p", "range", rangeText()));
    if (isInvalid(state.range)) {
      body.appendChild(el("p", "empty invalid", TXT_INVALID));
    } else {
      BUILDERS[name][1](body);
    }
    state.dirty[name] = false;
  }

  function ensureTab(name) {
    var panel = byId(TAB_IDS[TAB_NAMES.indexOf(name)]);
    if (!panel) { return; }
    if (!state.built[name]) {
      clear(panel);
      var controls = el("div", "controls");
      BUILDERS[name][0](controls);
      panel.appendChild(controls);
      var body = el("div", "tab-body");
      panel.appendChild(body);
      state.bodies[name] = body;
      state.built[name] = true;
      state.dirty[name] = true;
    }
    if (state.dirty[name]) { renderBody(name); }
  }

  function showTab(name) {
    state.active = name;
    var buttons = tabButtons();
    TAB_NAMES.forEach(function (n, i) {
      var panel = byId(TAB_IDS[i]);
      if (panel) { panel.hidden = n !== name; }
      if (buttons[i]) { buttons[i].setAttribute("aria-selected", n === name ? "true" : "false"); }
    });
    ensureTab(name);
  }

  function tabButtons() {
    var nav = byId("tabs");
    if (!nav) { return []; }
    var list = nav.getElementsByTagName("button");
    var out = [];
    for (var i = 0; i < list.length && out.length < TAB_NAMES.length; i++) { out.push(list[i]); }
    return out;
  }

  function setupTabs() {
    var nav = byId("tabs");
    if (!nav) { return; }
    var buttons = tabButtons();
    if (!buttons.length) {
      TAB_LABELS.forEach(function (label) {
        var b = el("button", "tab", label);
        b.setAttribute("type", "button");
        b.setAttribute("role", "tab");
        nav.appendChild(b);
      });
      buttons = tabButtons();
    }
    buttons.forEach(function (b, i) {
      b.addEventListener("click", function () { showTab(TAB_NAMES[i]); });
    });
  }

  function filtersChanged() {
    state.range = computeRange();
    TAB_NAMES.forEach(function (n) { state.dirty[n] = true; });
    ensureTab(state.active);
  }

  /* ------------------------------------------------------------------ */
  /* Bộ lọc ngày (Req 9)                                                  */
  /* ------------------------------------------------------------------ */

  var filterCtl = { form: null, preset: null, start: null, end: null, apply: null };

  function named(form, name, id) {
    var item = form.elements ? form.elements.namedItem(name) : null;
    return item || byId(id);
  }

  function ensureFilterControls(form) {
    var preset = named(form, "preset", "f-preset");
    if (!preset) {
      var lp = el("label", "pick");
      lp.appendChild(el("span", null, "Khoảng ngày: "));
      preset = el("select");
      preset.name = "preset";
      PRESETS.forEach(function (p) { preset.appendChild(option(p[0], p[1], false)); });
      lp.appendChild(preset);
      form.appendChild(lp);
    }
    var start = named(form, "start", "f-start");
    var end = named(form, "end", "f-end");
    if (!start || !end) {
      var ls = el("label", "pick");
      ls.appendChild(el("span", null, "Từ ngày: "));
      start = el("input");
      start.setAttribute("type", "date");
      start.name = "start";
      ls.appendChild(start);
      form.appendChild(ls);
      var le = el("label", "pick");
      le.appendChild(el("span", null, "Đến ngày: "));
      end = el("input");
      end.setAttribute("type", "date");
      end.name = "end";
      le.appendChild(end);
      form.appendChild(le);
    }
    var apply = byId("f-apply");
    if (!apply) {
      apply = el("button", "apply", "Áp dụng");
      apply.setAttribute("type", "button");
      form.appendChild(apply);
    }
    filterCtl.form = form;
    filterCtl.preset = preset;
    filterCtl.start = start;
    filterCtl.end = end;
    filterCtl.apply = apply;
  }

  function presetValue() {
    var p = filterCtl.preset;
    return p && typeof p.value === "string" ? p.value : "";
  }

  function setPresetControl(value) {
    var p = filterCtl.preset;
    if (!p) { return; }
    if (typeof p.length === "number" && p.tagName !== "SELECT") {
      for (var i = 0; i < p.length; i++) { p[i].checked = p[i].value === value; }
    } else if (p.tagName === "SELECT") {
      var found = false;
      for (var j = 0; j < p.options.length; j++) {
        if (p.options[j].value === value) { p.selectedIndex = j; found = true; }
      }
      if (!found) { p.selectedIndex = -1; }
    } else {
      p.checked = p.value === value;
    }
  }

  function syncDateInputs() {
    var r = state.range;
    var lo = isInvalid(r) ? null : rangeLo(r);
    var hi = isInvalid(r) ? null : rangeHi(r);
    filterCtl.start.value = keyIso(lo) || "";
    filterCtl.end.value = keyIso(hi) || "";
  }

  function applyCustom(ev) {
    if (ev) { ev.preventDefault(); }
    var s = filterCtl.start.value || "";
    var e = filterCtl.end.value || "";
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

  function defaultPreset() {
    var a = data.anchor_date_key;
    return a === null || a === undefined || a === -1 ? "all" : "30";
  }

  function setupFilters() {
    var form = byId("filters");
    if (!form) {
      form = el("form");
      var tabs = byId("tabs");
      if (tabs && tabs.parentNode) { tabs.parentNode.insertBefore(form, tabs); } else { document.body.appendChild(form); }
    }
    ensureFilterControls(form);
    form.addEventListener("submit", applyCustom);
    filterCtl.apply.addEventListener("click", applyCustom);
    form.addEventListener("change", function (ev) {
      var t = ev.target;
      if (!t || t.name !== "preset") { return; }
      var v = presetValue();
      if (!v) { return; }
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
  /* Header và banner (Req 5)                                             */
  /* ------------------------------------------------------------------ */

  function setText(id, text) {
    var node = byId(id);
    if (node) { node.textContent = text; }
  }

  function banner(container, cls, text) {
    container.appendChild(el("p", "banner " + cls, text));
  }

  function renderHeader() {
    setText("hdr-anchor", keyIso(data.anchor_date_key) || NULL_TEXT);
    setText("hdr-updated", data.kpi_generated_local || localText(data.kpi_generated_at));
    setText("hdr-generated", data.generated_local || localText(data.generated_at));
  }

  function renderBanners() {
    var box = byId("banners");
    if (!box) { return; }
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
  /* Khởi động                                                            */
  /* ------------------------------------------------------------------ */

  function fail() {
    var box = byId("banners") || document.body;
    clear(box);
    box.appendChild(el("p", "banner error", TXT_DATA_ERROR));
  }

  function readData() {
    var node = byId(DATA_BLOCK_ID);
    if (!node) { return null; }
    var parsed = JSON.parse(node.textContent);
    if (!parsed || typeof parsed !== "object") { return null; }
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
    if (!Core || !data) { fail(); return; }
    renderHeader();
    renderBanners();
    setupFilters();
    setupTabs();
    showTab("overview");
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
