/*
 * DashCore: lõi JavaScript thuần của Dashboard_HTML (ES2017, không thư viện, không DOM).
 *
 * Đặc tả chuẩn là Dashboard_Model Python `dwh_analytics/dashboard_model.py`; mỗi hàm ở đây là bản
 * camelCase của hàm Python cùng tên và cho cùng kết quả qua JSON (differential test, Property 13).
 * Không truy cập DOM, đối tượng toàn cục của trình duyệt hay thời gian hiện tại; không mạng.
 *
 * Quy ước khớp Python:
 * - Cộng số đo bằng double theo thứ tự dòng, bắt đầu từ 0; null là 0.
 * - round6(x) = Math.floor(x * 1e6 + 0.5) / 1e6.
 * - fmtNumber/csvNumber làm tròn như toFixed(6) (nửa xa 0 trên giá trị nhị phân chính xác).
 * - So sánh chuỗi theo đơn vị mã UTF-16 (toán tử < của JS).
 * - Ngày tính bằng số ngày nguyên kể từ 1970-01-01 (lịch Gregory), không phụ thuộc múi giờ.
 */
var DashCore = (function () {
  "use strict";

  var INVALID = "INVALID";
  var NULL_TEXT = "\u2014";
  var UNKNOWN_DATE_KEY = -1;
  var PRESET_DAYS = { "7": 7, "30": 30, "90": 90 };
  var ISO_DATE = /^[0-9]{4}-[0-9]{2}-[0-9]{2}$/;
  var CSV_TRIGGERS = ["=", "+", "-", "@", "\t", "\r"];

  /* ------------------------------------------------------------------------- */
  /* Ngày (lịch Gregory, năm 1..9999 như datetime.date của Python) */
  /* ------------------------------------------------------------------------- */

  function isLeap(y) {
    return (y % 4 === 0 && y % 100 !== 0) || y % 400 === 0;
  }

  function daysInMonth(y, m) {
    if (m === 2) return isLeap(y) ? 29 : 28;
    return (m === 4 || m === 6 || m === 9 || m === 11) ? 30 : 31;
  }

  function validYmd(y, m, d) {
    return y >= 1 && y <= 9999 && m >= 1 && m <= 12 && d >= 1 && d <= daysInMonth(y, m);
  }

  /* Số ngày kể từ 1970-01-01 (thuật toán days_from_civil). */
  function daysFromCivil(y, m, d) {
    y -= m <= 2 ? 1 : 0;
    var era = Math.floor(y / 400);
    var yoe = y - era * 400;
    var doy = Math.floor((153 * (m + (m > 2 ? -3 : 9)) + 2) / 5) + d - 1;
    var doe = yoe * 365 + Math.floor(yoe / 4) - Math.floor(yoe / 100) + doy;
    return era * 146097 + doe - 719468;
  }

  function civilFromDays(z) {
    z += 719468;
    var era = Math.floor(z / 146097);
    var doe = z - era * 146097;
    var yoe = Math.floor((doe - Math.floor(doe / 1460) + Math.floor(doe / 36524) - Math.floor(doe / 146096)) / 365);
    var y = yoe + era * 400;
    var doy = doe - (365 * yoe + Math.floor(yoe / 4) - Math.floor(yoe / 100));
    var mp = Math.floor((5 * doy + 2) / 153);
    var d = doy - Math.floor((153 * mp + 2) / 5) + 1;
    var m = mp < 10 ? mp + 3 : mp - 9;
    return [y + (m <= 2 ? 1 : 0), m, d];
  }

  var MIN_DAY = daysFromCivil(1, 1, 1);
  var MAX_DAY = daysFromCivil(9999, 12, 31);

  /** YYYYMMDD -> số ngày; null với -1 hoặc khóa không phải ngày hợp lệ (Python key_to_date). */
  function keyToDate(k) {
    if (typeof k !== "number" || !isFinite(k) || Math.floor(k) !== k || k < 10000101) return null;
    var y = Math.floor(k / 10000);
    var m = Math.floor(k / 100) % 100;
    var d = k % 100;
    if (!validYmd(y, m, d)) return null;
    return daysFromCivil(y, m, d);
  }

  /** Số ngày -> YYYYMMDD (Python date_to_key). */
  function dateToKey(day) {
    var c = civilFromDays(day);
    return c[0] * 10000 + c[1] * 100 + c[2];
  }

  /* Cộng ngày; ra ngoài năm 1..9999 thì ném lỗi như OverflowError của Python. */
  function addDays(day, n) {
    var r = day + n;
    if (r < MIN_DAY || r > MAX_DAY) throw new RangeError("ngày ngoài phạm vi");
    return r;
  }

  function pad(n, w) {
    var s = String(n);
    while (s.length < w) s = "0" + s;
    return s;
  }

  /** YYYYMMDD -> "YYYY-MM-DD"; null khi khóa không hợp lệ (tiện ích cho giao diện). */
  function keyToIso(k) {
    var day = keyToDate(k);
    if (day === null) return null;
    var c = civilFromDays(day);
    return pad(c[0], 4) + "-" + pad(c[1], 2) + "-" + pad(c[2], 2);
  }

  /** "YYYY-MM-DD" (ngày có thật, năm 0001..9999) -> số ngày; sai -> null. */
  function parseIso(s) {
    if (typeof s !== "string" || !ISO_DATE.test(s)) return null;
    var y = parseInt(s.slice(0, 4), 10);
    var m = parseInt(s.slice(5, 7), 10);
    var d = parseInt(s.slice(8, 10), 10);
    if (!validYmd(y, m, d)) return null;
    return daysFromCivil(y, m, d);
  }

  /** "YYYY-MM-DD" -> YYYYMMDD; sai -> null (tiện ích cho giao diện). */
  function isoToKey(s) {
    var day = parseIso(s);
    return day === null ? null : dateToKey(day);
  }

  function makeRange(lo, hi, includeUnknown) {
    return { lo: lo, hi: hi, include_unknown: includeUnknown };
  }

  /**
   * Filter_State ngày -> Range {lo, hi, include_unknown} hoặc INVALID (Python resolve_range).
   * Preset không hợp lệ ném lỗi.
   */
  function resolveRange(anchor, preset, start, end) {
    if (preset === "all") return makeRange(null, null, true);
    if (preset === "7" || preset === "30" || preset === "90") {
      var a = (anchor === null || anchor === undefined) ? null : keyToDate(anchor);
      if (a === null) return makeRange(null, null, true);
      return makeRange(dateToKey(addDays(a, -(PRESET_DAYS[preset] - 1))), dateToKey(a), false);
    }
    if (preset === "custom") {
      var s = parseIso(start);
      var e = parseIso(end);
      if (s === null || e === null || s > e) return INVALID;
      return makeRange(dateToKey(s), dateToKey(e), false);
    }
    throw new Error("preset không hợp lệ");
  }

  /** Dòng có date_key thuộc r hay không (-1 theo include_unknown). */
  function inRange(dateKey, r) {
    if (dateKey === UNKNOWN_DATE_KEY) return r.include_unknown;
    return (r.lo === null || r.lo === undefined || dateKey >= r.lo) &&
      (r.hi === null || r.hi === undefined || dateKey <= r.hi);
  }

  /* ------------------------------------------------------------------------- */
  /* Tổng hợp */
  /* ------------------------------------------------------------------------- */

  function num(v) {
    return (v === null || v === undefined) ? 0 : Number(v);
  }

  function round6(x) {
    return Math.floor(x * 1e6 + 0.5) / 1e6;
  }

  function ratio(n, d) {
    return d === 0 ? null : round6(n / d);
  }

  /** Thẻ KPI của khoảng (Python overview). */
  function overview(days, r) {
    var oc = 0, ex = 0, trc = 0, mq = 0, eq = 0;
    for (var i = 0; i < days.length; i++) {
      var row = days[i];
      if (!inRange(row[0], r)) continue;
      oc += num(row[1]);
      ex += num(row[2]);
      eq += num(row[4]);
      trc += num(row[6]);
      mq += num(row[7]);
    }
    return {
      order_count: oc,
      executed_order_count: ex,
      trade_row_count: trc,
      match_qty: mq,
      exec_qty: eq,
      ratio: ratio(oc, ex)
    };
  }

  /** Khối lượng khớp theo ngày: [[date_key, match_qty], ...] mỗi ngày lịch (Python daily_series). */
  function dailySeries(days, r) {
    var perDay = new Map();
    var loData = null, hiData = null;
    for (var i = 0; i < days.length; i++) {
      var row = days[i];
      var k = row[0];
      if (k === UNKNOWN_DATE_KEY || !inRange(k, r)) continue;
      perDay.set(k, (perDay.has(k) ? perDay.get(k) : 0) + num(row[7]));
      if (loData === null || k < loData) loData = k;
      if (hiData === null || k > hiData) hiData = k;
    }
    var lo = (r.lo !== null && r.lo !== undefined) ? r.lo : loData;
    var hi = (r.hi !== null && r.hi !== undefined) ? r.hi : hiData;
    var d = lo !== null ? keyToDate(lo) : null;
    var last = hi !== null ? keyToDate(hi) : null;
    if (d === null || last === null) return [];
    var out = [];
    while (d <= last) {
      var key = dateToKey(d);
      out.push([key, perDay.has(key) ? perDay.get(key) : 0]);
      d = addDays(d, 1);
    }
    return out;
  }

  /** So sánh theo đơn vị mã UTF-16: -1, 0 hoặc 1. */
  function compareUtf16(a, b) {
    return a < b ? -1 : (a > b ? 1 : 0);
  }

  function cmpNum(a, b) {
    return a < b ? -1 : (a > b ? 1 : 0);
  }

  /** Lát theo nhóm: [[group_idx, exec_qty, order_count, executed], ...] (Python group_slices). */
  function groupSlices(groupDays, groups, r, selected) {
    var keep = (selected === null || selected === undefined) ? null : new Set(selected);
    var acc = new Map();
    for (var i = 0; i < groupDays.length; i++) {
      var row = groupDays[i];
      if (!inRange(row[0], r)) continue;
      var gi = row[1];
      if (keep !== null && !keep.has(gi)) continue;
      var a = acc.get(gi);
      if (a === undefined) { a = [0, 0, 0]; acc.set(gi, a); }
      a[0] += num(row[4]);
      a[1] += num(row[2]);
      a[2] += num(row[3]);
    }
    var keys = Array.from(acc.keys());
    keys.sort(function (x, y) {
      var cx = groups[x], cy = groups[y];
      var nx = cx === null || cx === undefined, ny = cy === null || cy === undefined;
      if (nx !== ny) return nx ? 1 : -1;
      var c = compareUtf16(nx ? "" : cx, ny ? "" : cy);
      return c !== 0 ? c : cmpNum(x, y);
    });
    return keys.map(function (g) {
      var v = acc.get(g);
      return [g, v[0], v[1], v[2]];
    });
  }

  /** Mã hoặc tên chứa needle (trim, không phân biệt hoa thường); rỗng khớp mọi dòng. */
  function matchesSearch(code, name, needle) {
    var n = (needle || "").trim().toLowerCase();
    if (!n) return true;
    return (code || "").toLowerCase().indexOf(n) !== -1 || (name || "").toLowerCase().indexOf(n) !== -1;
  }

  /** Bảng thành viên đã xếp hạng của khoảng (Python member_rows). */
  function memberRows(memberDays, members, r, search) {
    var acc = new Map();
    var totalExec = 0;
    for (var i = 0; i < memberDays.length; i++) {
      var row = memberDays[i];
      if (!inRange(row[0], r)) continue;
      var a = acc.get(row[1]);
      if (a === undefined) { a = [0, 0, 0, 0, 0]; acc.set(row[1], a); }
      a[0] += num(row[2]);
      a[1] += num(row[3]);
      a[2] += num(row[5]);
      a[3] += num(row[6]);
      a[4] += num(row[7]);
      totalExec += num(row[5]);
    }

    function codeOf(idx) {
      return members[idx][0] || "";
    }

    function orderCmp(x, y) {
      var ex = acc.get(x)[2], ey = acc.get(y)[2];
      if (ex !== ey) return ex > ey ? -1 : 1;
      var c = compareUtf16(codeOf(x), codeOf(y));
      return c !== 0 ? c : cmpNum(x, y);
    }

    var kept = [];
    acc.forEach(function (v, idx) {
      if (v[0] > 0 || v[3] + v[4] > 0) kept.push(idx);
    });
    var rankable = kept.filter(function (idx) {
      return !members[idx][2] && acc.get(idx)[0] > 0;
    }).sort(orderCmp);
    var rankOf = new Map();
    for (var n = 0; n < rankable.length; n++) rankOf.set(rankable[n], n + 1);
    var rest = kept.filter(function (idx) { return !rankOf.has(idx); }).sort(orderCmp);

    var ordered = rankable.concat(rest);
    var out = [];
    for (var j = 0; j < ordered.length; j++) {
      var m = ordered[j];
      if (!matchesSearch(members[m][0], members[m][1], search)) continue;
      var v = acc.get(m);
      out.push({
        rank: rankOf.has(m) ? rankOf.get(m) : null,
        idx: m,
        order_count: v[0],
        executed: v[1],
        exec_qty: v[2],
        share: ratio(v[2], totalExec),
        buy: v[3],
        sell: v[4]
      });
    }
    return out;
  }

  /** Dòng có hạng 1..10, theo hạng. */
  function top10(rows) {
    return rows.filter(function (x) {
      return x.rank !== null && x.rank !== undefined && x.rank <= 10;
    }).sort(function (a, b) { return cmpNum(a.rank, b.rank); });
  }

  /** Điểm phân tán [[idx, order_count, executed], ...]. */
  function scatter(rows) {
    return rows.map(function (x) { return [x.idx, x.order_count, x.executed]; });
  }

  /** Dòng OHLC thuộc khoảng, khớp hợp đồng và mã hàng hóa (Python ohlc_rows). */
  function ohlcRows(ohlc, contracts, r, contractIdx, commodity) {
    var noContract = contractIdx === null || contractIdx === undefined;
    var noCommodity = commodity === null || commodity === undefined;
    var out = [];
    for (var i = 0; i < ohlc.length; i++) {
      var row = ohlc[i];
      if (!inRange(row[0], r)) continue;
      if (!noContract && row[1] !== contractIdx) continue;
      if (!noCommodity && contracts[row[1]][3] !== commodity) continue;
      out.push({ row: row.slice(), pos: i });
    }
    out.sort(function (a, b) {
      var c = cmpNum(b.row[0], a.row[0]);
      if (c !== 0) return c;
      c = compareUtf16(contracts[a.row[1]][1] || "", contracts[b.row[1]][1] || "");
      if (c !== 0) return c;
      c = cmpNum(a.row[1], b.row[1]);
      return c !== 0 ? c : a.pos - b.pos;
    });
    return out.map(function (x) { return x.row; });
  }

  /* ------------------------------------------------------------------------- */
  /* Sắp xếp bảng */
  /* ------------------------------------------------------------------------- */

  function isNumber(v) {
    return typeof v === "number" && isFinite(v);
  }

  /* 0 = số, 1 = chuỗi, 2 = NULL (mọi giá trị khác). */
  function kind(v) {
    if (isNumber(v)) return 0;
    if (typeof v === "string") return 1;
    return 2;
  }

  function cmpValues(a, b) {
    var ka = kind(a), kb = kind(b);
    if (ka !== kb) return ka < kb ? -1 : 1;
    if (ka === 0) return cmpNum(a, b);
    if (ka === 1) return compareUtf16(a, b);
    return 0;
  }

  /** Sắp ổn định theo cột col; NULL luôn cuối; desc đảo thứ tự giá trị khác NULL (Python sort_rows). */
  function sortRows(rows, col, desc) {
    var sign = desc ? -1 : 1;
    var dec = rows.map(function (row, pos) { return { row: row, pos: pos }; });
    dec.sort(function (x, y) {
      var a = x.row[col], b = y.row[col];
      var na = kind(a) === 2, nb = kind(b) === 2;
      var c;
      if (na || nb) c = (na && nb) ? 0 : (na ? 1 : -1);
      else c = sign * cmpValues(a, b);
      return c !== 0 ? c : x.pos - y.pos;
    });
    return dec.map(function (x) { return x.row; });
  }

  /* ------------------------------------------------------------------------- */
  /* Định dạng số và CSV */
  /* ------------------------------------------------------------------------- */

  /* Chữ số thập phân chính xác của số nguyên double dương >= 1e21 (toFixed trả dạng mũ ở đây). */
  function bigIntegerDigits(x) {
    var e = 0;
    var m = x;
    while (m >= 9007199254740992) { m /= 2; e++; }
    var digits = String(m).split("").reverse().map(Number);
    for (var k = 0; k < e; k++) {
      var carry = 0;
      for (var i = 0; i < digits.length; i++) {
        var v = digits[i] * 2 + carry;
        digits[i] = v % 10;
        carry = v >= 10 ? 1 : 0;
      }
      if (carry) digits.push(carry);
    }
    return digits.reverse().join("");
  }

  /* Như x.toFixed(6) rồi bỏ số 0 cuối: [dấu, phần nguyên, phần thập phân]; -0 không dấu. */
  function fixed6(x) {
    var sign = x < 0 ? "-" : "";
    var ax = Math.abs(x);
    var whole, frac;
    if (ax >= 1e21) {
      whole = bigIntegerDigits(ax);
      frac = "";
    } else {
      var text = ax.toFixed(6);
      var dot = text.indexOf(".");
      whole = text.slice(0, dot);
      frac = text.slice(dot + 1).replace(/0+$/, "");
    }
    if (/^0*$/.test(whole) && frac === "") {
      sign = "";
      whole = "0";
    }
    return [sign, whole, frac];
  }

  function group3(whole) {
    var head = whole.length % 3 || 3;
    var parts = [whole.slice(0, head)];
    for (var i = head; i < whole.length; i += 3) parts.push(whole.slice(i, i + 3));
    return parts.join(".");
  }

  /** Số kiểu Việt Nam: "." nhóm nghìn, "," thập phân, tối đa 6 chữ số; NULL/không hữu hạn -> "—". */
  function fmtNumber(x) {
    if (!isNumber(x)) return NULL_TEXT;
    var p = fixed6(x);
    return p[0] + group3(p[1]) + (p[2] ? "," + p[2] : "");
  }

  /** Số dạng máy đọc cho CSV: không nhóm nghìn, "." thập phân; NULL/không hữu hạn -> "". */
  function csvNumber(x) {
    if (!isNumber(x)) return "";
    var p = fixed6(x);
    return p[0] + p[1] + (p[2] ? "." + p[2] : "");
  }

  function csvCell(v) {
    if (isNumber(v)) return csvNumber(v);
    if (typeof v === "string") {
      if (v.length > 0 && CSV_TRIGGERS.indexOf(v.charAt(0)) !== -1) v = "'" + v;
      return "\"" + v.replace(/"/g, "\"\"") + "\"";
    }
    return "";
  }

  function csvLine(cells) {
    /* Dòng một ô NULL ghi "" để bộ đọc CSV không coi là dòng trống. */
    if (cells.length === 1 && csvCell(cells[0]) === "") return "\"\"";
    return cells.map(csvCell).join(",");
  }

  /** CSV_Export: BOM, ",", quote mọi ô chuỗi, số dạng máy đọc, NULL rỗng, CRLF, tiền tố "'" chặn công thức. */
  function toCsv(headers, rows) {
    var out = "\ufeff" + csvLine(headers) + "\r\n";
    for (var i = 0; i < rows.length; i++) out += csvLine(rows[i]) + "\r\n";
    return out;
  }

  /* ------------------------------------------------------------------------- */
  /* Display_Function (dwh-dashboard-ui, Req 16): bản JS của các hàm Python cùng tên, */
  /* cùng thứ tự phép tính để kết quả double trùng khớp (differential test, Property 9). */
  /* ------------------------------------------------------------------------- */

  /** Previous_Range: khoảng liền trước r cùng số ngày lịch; null khi không xác định (Python prev_range). */
  function prevRange(r) {
    if (!r || typeof r !== "object" || r.lo === null || r.hi === null || r.lo === undefined || r.hi === undefined) return null;
    var lo = keyToDate(r.lo), hi = keyToDate(r.hi);
    if (lo === null || hi === null || hi < lo) return null;
    var n = hi - lo + 1;
    try {
      return makeRange(dateToKey(addDays(lo, -n)), dateToKey(addDays(lo, -1)), false);
    } catch (e) {
      return null;
    }
  }

  /** round6((cur - prev) / |prev|); null khi có NULL/không hữu hạn, prev = 0, hoặc tỷ số không hữu hạn / |tỷ số| >= 1e302 (Python pct_change). */
  function pctChange(cur, prev) {
    if (!isNumber(cur) || !isNumber(prev) || prev === 0) return null;
    var q = (cur - prev) / Math.abs(prev);
    if (!isFinite(q) || Math.abs(q) >= 1e302) return null;
    var v = round6(q);
    return isFinite(v) ? v : null;
  }

  /** Tỷ lệ -> phần trăm kiểu Việt Nam, 1 chữ số thập phân, có dấu; NULL hoặc |x*100| >= 1e15 -> "—". */
  function fmtPercent(x) {
    if (!isNumber(x)) return NULL_TEXT;
    var v = x * 100;
    if (!isFinite(v) || Math.abs(v) >= 1e15) return NULL_TEXT;
    var s = Math.abs(v).toFixed(1);
    if (s === "0.0") return "0%";
    var parts = s.split(".");
    return (v > 0 ? "+" : "-") + group3(parts[0]) + (parts[1] === "0" ? "" : "," + parts[1]) + "%";
  }

  /** Vạch trục [0, step, ..., n*step], step = d * 10^k với d thuộc 1, 2, 2.5, 5 (Python nice_ticks). */
  function niceTicks(m, count) {
    if (count === undefined) count = 4;
    count = Math.min(Math.max(Math.trunc(count), 1), 20);
    if (!isNumber(m) || m <= 0) return [0, 1];
    var raw = m / count, mag = 1;
    while (mag * 10 <= raw) mag *= 10;
    while (mag > raw) mag /= 10;
    var step = 10 * mag, ds = [1, 2, 2.5, 5];
    for (var i = 0; i < ds.length; i++) {
      if (ds[i] * mag >= raw) { step = ds[i] * mag; break; }
    }
    var n = Math.ceil(m / step);
    if (n * step < m) n += 1;
    var out = [];
    for (var j = 0; j <= n; j++) out.push(j * step);
    return out;
  }

  /** Tối đa k chỉ số trải đều trên [0, n), gồm 0 và n - 1 (Python tick_indices). */
  function tickIndices(n, k) {
    if (n <= 0 || k <= 0) return [];
    if (n === 1 || k === 1) return [0];
    var kk = Math.min(k, n), out = [];
    for (var i = 0; i < kk; i++) out.push(Math.floor((i * (n - 1) * 2 + (kk - 1)) / (2 * (kk - 1))));
    return out;
  }

  /** [[date_key, close], ...] của hợp đồng trong r, bỏ -1 và close NULL, ngày tăng dần ổn định (Python close_series). */
  function closeSeries(ohlc, r, contractIdx) {
    if (contractIdx === null || contractIdx === undefined || !r || typeof r !== "object") return [];
    var out = [];
    for (var i = 0; i < ohlc.length; i++) {
      var row = ohlc[i];
      if (row[1] === contractIdx && row[0] !== UNKNOWN_DATE_KEY && inRange(row[0], r) && isNumber(row[5])) {
        out.push({ p: [row[0], row[5]], pos: i });
      }
    }
    out.sort(function (a, b) {
      var c = cmpNum(a.p[0], b.p[0]);
      return c !== 0 ? c : a.pos - b.pos;
    });
    return out.map(function (x) { return x.p; });
  }

  /** "up" / "down" / "flat" theo close so với open; null khi có NULL (Python ohlc_direction). */
  function ohlcDirection(open, close) {
    if (!isNumber(open) || !isNumber(close)) return null;
    return close > open ? "up" : (close < open ? "down" : "flat");
  }

  /** Tỷ trọng round6(max(v, 0) / tổng phần dương), cộng theo thứ tự; tổng không dương -> toàn null (Python shares). */
  function shares(values) {
    var pos = values.map(function (v) { return isNumber(v) ? Math.max(v, 0) : 0; });
    var total = 0;
    for (var i = 0; i < pos.length; i++) total += pos[i];
    if (!(total > 0)) return pos.map(function () { return null; });
    return pos.map(function (p) { return round6(p / total); });
  }

  return {
    INVALID: INVALID,
    NULL_TEXT: NULL_TEXT,
    PRESET_DAYS: PRESET_DAYS,
    keyToDate: keyToDate,
    dateToKey: dateToKey,
    keyToIso: keyToIso,
    isoToKey: isoToKey,
    resolveRange: resolveRange,
    inRange: inRange,
    overview: overview,
    dailySeries: dailySeries,
    groupSlices: groupSlices,
    memberRows: memberRows,
    top10: top10,
    scatter: scatter,
    ohlcRows: ohlcRows,
    sortRows: sortRows,
    round6: round6,
    fmtNumber: fmtNumber,
    csvNumber: csvNumber,
    toCsv: toCsv,
    matchesSearch: matchesSearch,
    compareUtf16: compareUtf16,
    prevRange: prevRange,
    pctChange: pctChange,
    fmtPercent: fmtPercent,
    niceTicks: niceTicks,
    tickIndices: tickIndices,
    closeSeries: closeSeries,
    ohlcDirection: ohlcDirection,
    shares: shares
  };
})();

if (typeof module !== "undefined") module.exports = DashCore;
