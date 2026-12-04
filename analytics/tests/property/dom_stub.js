/*
 * DOM_Stub (dwh-dashboard-ui, design mục 6): mô phỏng DOM tối thiểu cho UI_Smoke_Harness trong node.
 *
 * Xuất:
 * - makeDocument(tree): document dựng từ cây JSON của body (định dạng của serialize).
 * - makeEnvironment(tree): { document, Blob, URL, setTimeout, clearTimeout, flush, fire, downloads, errors }.
 * - serialize(node): cây JSON {"tag", "ns": "html"|"svg", "attrs", "children", "text"}; nút văn bản {"text"}.
 *   "text" của phần tử là văn bản nối của các con khi mọi con là nút văn bản (chuỗi rỗng khi không có con),
 *   null khi có phần tử con. Phần tử input/select/option có thêm "props" (trạng thái IDL không phản chiếu
 *   ra thuộc tính: value/checked, value/selectedIndex, selected).
 *
 * Chỉ có đúng tập thành viên của design mục 6 (cũng là tập Dashboard_UI được phép dùng, U5). Mọi trạng thái
 * nội bộ nằm trong WeakMap; mọi nút, sự kiện và Blob gọi Object.preventExtensions sau khi tạo, nên gán thuộc
 * tính lạ (style, innerHTML, outerHTML, on*) ném TypeError trong strict mode. Thành viên dành cho phần tử
 * điều khiển (value, checked, selected, disabled, name, type, href, download) chỉ đọc được trên thẻ phù hợp
 * (thẻ khác đọc ra undefined) và ghi trên thẻ khác ném TypeError.
 *
 * Sự kiện nổi bọt lên tổ tiên rồi tới document (trừ focus, blur, mouseenter, mouseleave). Ngoại lệ trong
 * trình xử lý không lan ra người gọi (giống trình duyệt) mà được ghi vào errors để harness báo lỗi.
 * click(): radio đặt checked rồi phát input và change nổi bọt (không phát khi đã chọn sẵn); checkbox đảo
 * trạng thái; nút submit (mặc định của button) trong form phát submit, và submit không bị preventDefault
 * được ghi là lỗi FormSubmit (trang sẽ tải lại); thẻ a có download và href blob ghi vào downloads.
 * Không mở mạng, không đọc file.
 */
"use strict";

var SVG_NS = "http://www.w3.org/2000/svg";
var HTML_NS = "http://www.w3.org/1999/xhtml";
var NON_BUBBLING = { focus: true, blur: true, mouseenter: true, mouseleave: true, load: true };
var FORM_TAGS = { input: true, select: true, button: true, form: true, fieldset: true, textarea: true };
var DISABLE_TAGS = { input: true, select: true, option: true, button: true, fieldset: true, textarea: true };
var VALUE_TAGS = { input: true, select: true, option: true, button: true, textarea: true };
var MAX_TIMER_RUNS = 10000;

var S = new WeakMap();

function domError(name, message) {
  var e = new Error(message);
  e.name = name;
  return e;
}

function st(node) {
  var s = S.get(node);
  if (!s) { throw new TypeError("không phải nút của DOM_Stub"); }
  return s;
}

function isHtml(s) { return s.kind === "element" && s.ns === HTML_NS; }

function htmlTag(s, tag) { return isHtml(s) && s.tag === tag; }

function unsupported(member, s) {
  return new TypeError(member + " không được DOM_Stub hỗ trợ trên <" + (s.tag || s.kind) + ">");
}

/* ------------------------------------------------------------------ */
/* Duyệt cây                                                          */
/* ------------------------------------------------------------------ */

function walk(node, fn) {
  var s = st(node);
  for (var i = 0; i < s.children.length; i++) {
    var c = s.children[i];
    if (st(c).kind === "element") {
      if (fn(c) === true) { return true; }
      if (walk(c, fn) === true) { return true; }
    }
  }
  return false;
}

function textOf(node) {
  var s = st(node);
  if (s.kind === "text") { return s.data; }
  var out = "";
  for (var i = 0; i < s.children.length; i++) { out += textOf(s.children[i]); }
  return out;
}

function contains(root, node) {
  for (var n = node; n; n = st(n).parent) { if (n === root) { return true; } }
  return false;
}

function rootOf(node) {
  var n = node;
  while (st(n).parent) { n = st(n).parent; }
  return n;
}

function ancestorTag(node, tag) {
  for (var n = st(node).parent; n; n = st(n).parent) {
    if (htmlTag(st(n), tag)) { return n; }
  }
  return null;
}

/* ------------------------------------------------------------------ */
/* Sự kiện                                                            */
/* ------------------------------------------------------------------ */

var EventProto = {};
function evGetter(name) {
  Object.defineProperty(EventProto, name, {
    enumerable: true,
    get: function () { return st(this)[name]; }
  });
}
["type", "target", "currentTarget", "key", "clientX", "clientY", "defaultPrevented"].forEach(evGetter);
EventProto.preventDefault = function () { st(this).defaultPrevented = true; };
EventProto.stopPropagation = function () { st(this).stopped = true; };

function makeEvent(type, init) {
  init = init || {};
  var ev = Object.create(EventProto);
  S.set(ev, {
    kind: "event", type: String(type), target: null, currentTarget: null,
    key: init.key === undefined ? "" : String(init.key),
    clientX: typeof init.clientX === "number" ? init.clientX : 0,
    clientY: typeof init.clientY === "number" ? init.clientY : 0,
    defaultPrevented: false, stopped: false, dispatched: false
  });
  return Object.preventExtensions(ev);
}

function dispatch(node, ev) {
  var es = st(ev);
  if (es.kind !== "event") { throw new TypeError("dispatchEvent cần sự kiện của DOM_Stub"); }
  if (es.dispatched) { throw domError("InvalidStateError", "sự kiện đã được phát"); }
  es.dispatched = true;
  var env = st(node).env;
  var path = [];
  for (var n = node; n; n = st(n).parent) { path.push(n); }
  if (path[path.length - 1] === env.body) { path.push(env.document); }
  if (NON_BUBBLING[es.type]) { path = [node]; }
  es.target = node;
  for (var i = 0; i < path.length; i++) {
    es.currentTarget = path[i];
    var list = (st(path[i]).listeners[es.type] || []).slice();
    for (var j = 0; j < list.length; j++) {
      try {
        list[j].call(path[i], ev);
      } catch (err) {
        env.errors.push(err);
      }
    }
    if (es.stopped) { break; }
  }
  es.currentTarget = null;
  return !es.defaultPrevented;
}

function fire(node, type, init) { return dispatch(node, makeEvent(type, init)); }

function addListener(type, fn) {
  if (typeof fn !== "function") { return; }
  var ls = st(this).listeners;
  var key = String(type);
  if (!Object.prototype.hasOwnProperty.call(ls, key)) { ls[key] = []; }
  if (ls[key].indexOf(fn) < 0) { ls[key].push(fn); }
}

function removeListener(type, fn) {
  var ls = st(this).listeners;
  var list = ls[String(type)];
  if (!list) { return; }
  var i = list.indexOf(fn);
  if (i >= 0) { list.splice(i, 1); }
}

/* ------------------------------------------------------------------ */
/* Nút: phần chung của phần tử và fragment                            */
/* ------------------------------------------------------------------ */

function newState(env, kind) {
  return { env: env, kind: kind, parent: null, children: [], listeners: Object.create(null) };
}

function makeText(env, data) {
  var t = Object.create(TextProto);
  var s = newState(env, "text");
  s.data = String(data);
  S.set(t, s);
  return Object.preventExtensions(t);
}

function detach(child) {
  var cs = st(child);
  if (!cs.parent) { return; }
  var ps = st(cs.parent);
  var i = ps.children.indexOf(child);
  if (i >= 0) { ps.children.splice(i, 1); }
  cs.parent = null;
  var env = cs.env;
  if (env.active && contains(child, env.active)) { env.active = null; }
}

function insertBefore(child, ref) {
  var ps = st(this);
  var cs = S.get(child);
  if (!cs || cs.kind === "event" || cs.kind === "document" || cs.kind === "blob") {
    throw new TypeError("appendChild/insertBefore cần nút của DOM_Stub");
  }
  if (cs.env !== ps.env) { throw domError("WrongDocumentError", "nút thuộc document khác"); }
  if (ref !== null && ref !== undefined && (!S.get(ref) || st(ref).parent !== this)) {
    throw domError("NotFoundError", "nút tham chiếu không phải con của nút này");
  }
  if (ps.kind === "text") { throw domError("HierarchyRequestError", "nút văn bản không có con"); }
  if (cs.kind === "fragment") {
    var moved = cs.children.slice();
    for (var i = 0; i < moved.length; i++) { insertBefore.call(this, moved[i], ref); }
    return child;
  }
  if (contains(child, this)) { throw domError("HierarchyRequestError", "không thể chèn tổ tiên vào hậu duệ"); }
  if (child === ref) { return child; }
  detach(child);
  var at = ref === null || ref === undefined ? ps.children.length : ps.children.indexOf(ref);
  ps.children.splice(at, 0, child);
  cs.parent = this;
  return child;
}

function setText(node, value) {
  var s = st(node);
  s.children.slice().forEach(detach);
  var v = value === null || value === undefined ? "" : String(value);
  if (v !== "") { insertBefore.call(node, makeText(s.env, v), null); }
}

function getByTag(name) {
  var want = String(name);
  var lower = want.toLowerCase();
  var out = [];
  walk(this, function (n) {
    var s = st(n);
    if (want === "*" || (isHtml(s) ? s.tag === lower : s.tag === want)) { out.push(n); }
  });
  return out;
}

var ParentProto = {};
function def(proto, name, getter, setter) {
  Object.defineProperty(proto, name, { enumerable: true, get: getter, set: setter });
}

def(ParentProto, "parentNode", function () { return st(this).parent; });
def(ParentProto, "childNodes", function () { return st(this).children.slice(); });
def(ParentProto, "children", function () {
  return st(this).children.filter(function (c) { return st(c).kind === "element"; });
});
def(ParentProto, "firstChild", function () { var c = st(this).children; return c.length ? c[0] : null; });
def(ParentProto, "lastChild", function () { var c = st(this).children; return c.length ? c[c.length - 1] : null; });
def(ParentProto, "textContent", function () { return textOf(this); }, function (v) { setText(this, v); });
ParentProto.appendChild = function (child) { return insertBefore.call(this, child, null); };
ParentProto.insertBefore = function (child, ref) { return insertBefore.call(this, child, ref === undefined ? null : ref); };
ParentProto.removeChild = function (child) {
  if (!S.get(child) || st(child).parent !== this) { throw domError("NotFoundError", "nút không phải con của nút này"); }
  detach(child);
  return child;
};
ParentProto.getElementsByTagName = getByTag;
ParentProto.addEventListener = addListener;
ParentProto.removeEventListener = removeListener;
ParentProto.dispatchEvent = function (ev) { return dispatch(this, ev); };

var FragmentProto = Object.create(ParentProto);
def(FragmentProto, "nodeType", function () { return 11; });

var TextProto = {};
def(TextProto, "nodeType", function () { return 3; });
def(TextProto, "parentNode", function () { return st(this).parent; });
def(TextProto, "textContent", function () { return st(this).data; }, function (v) {
  st(this).data = v === null || v === undefined ? "" : String(v);
});

/* ------------------------------------------------------------------ */
/* Phần tử                                                            */
/* ------------------------------------------------------------------ */

var NAME_RE = /^[^\s"'>\/=\u0000-\u001f]+$/;

function attrName(s, name) {
  var n = String(name);
  if (!NAME_RE.test(n)) { throw domError("InvalidCharacterError", "tên thuộc tính không hợp lệ: " + n); }
  return isHtml(s) ? n.toLowerCase() : n;
}

function boolReflect(tags, attr) {
  return [function () {
    var s = st(this);
    if (tags && !(isHtml(s) && tags[s.tag])) { return undefined; }
    return s.attrs.has(attr);
  }, function (v) {
    var s = st(this);
    if (tags && !(isHtml(s) && tags[s.tag])) { throw unsupported(attr, s); }
    if (v) { s.attrs.set(attr, ""); } else { s.attrs.delete(attr); }
  }];
}

function strReflect(tags, attr) {
  return [function () {
    var s = st(this);
    if (tags && !(isHtml(s) && tags[s.tag])) { return undefined; }
    return s.attrs.has(attr) ? s.attrs.get(attr) : "";
  }, function (v) {
    var s = st(this);
    if (tags && !(isHtml(s) && tags[s.tag])) { throw unsupported(attr, s); }
    s.attrs.set(attr, String(v));
  }];
}

function inputType(s) {
  var t = s.attrs.has("type") ? s.attrs.get("type").toLowerCase() : "";
  if (s.tag === "button") { return t === "button" || t === "reset" ? t : "submit"; }
  return t || "text";
}

function isCheckable(s) {
  if (!htmlTag(s, "input")) { return false; }
  var t = inputType(s);
  return t === "radio" || t === "checkbox";
}

function validDate(v) {
  var m = /^(\d{4,})-(\d{2})-(\d{2})$/.exec(v);
  if (!m) { return false; }
  var y = Number(m[1]), mo = Number(m[2]), d = Number(m[3]);
  if (y < 1 || mo < 1 || mo > 12 || d < 1) { return false; }
  var days = [31, (y % 4 === 0 && y % 100 !== 0) || y % 400 === 0 ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  return d <= days[mo - 1];
}

function sanitize(s, v) {
  if (htmlTag(s, "input") && inputType(s) === "date" && v !== "" && !validDate(v)) { return ""; }
  return v;
}

function getChecked(node) {
  var s = st(node);
  return s.checked !== undefined ? s.checked : s.attrs.has("checked");
}

function setChecked(node, v) {
  var s = st(node);
  s.checked = !!v;
  if (s.checked && inputType(s) === "radio" && s.attrs.has("name") && s.attrs.get("name") !== "") {
    var name = s.attrs.get("name");
    var root = rootOf(node);
    walk(root, function (n) {
      var o = st(n);
      if (n !== node && htmlTag(o, "input") && inputType(o) === "radio" && o.attrs.get("name") === name) {
        o.checked = false;
      }
    });
  }
}

function optionValue(o) {
  var s = st(o);
  return s.attrs.has("value") ? s.attrs.get("value") : textOf(o);
}

function ownerSelect(option) {
  var p = st(option).parent;
  if (p && htmlTag(st(p), "optgroup")) { p = st(p).parent; }
  return p && htmlTag(st(p), "select") ? p : null;
}

function optionsOf(select) {
  var out = [];
  st(select).children.forEach(function (c) {
    var s = st(c);
    if (htmlTag(s, "option")) { out.push(c); }
    else if (htmlTag(s, "optgroup")) {
      s.children.forEach(function (g) { if (htmlTag(st(g), "option")) { out.push(g); } });
    }
  });
  return out;
}

function explicitSelected(o) {
  var s = st(o);
  return s.selected !== undefined ? s.selected : s.attrs.has("selected");
}

function selectedIndexOf(select) {
  var opts = optionsOf(select);
  var idx = -1;
  for (var i = 0; i < opts.length; i++) { if (explicitSelected(opts[i])) { idx = i; } }
  if (idx < 0 && opts.length && !st(select).forcedNone) { idx = 0; }
  return idx;
}

function setSelectedIndex(select, idx) {
  var opts = optionsOf(select);
  opts.forEach(function (o, i) { st(o).selected = i === idx; });
  st(select).forcedNone = !(idx >= 0 && idx < opts.length);
}

var ElementProto = Object.create(ParentProto);
def(ElementProto, "nodeType", function () { return 1; });
def(ElementProto, "tagName", function () { var s = st(this); return isHtml(s) ? s.tag.toUpperCase() : s.tag; });
def(ElementProto, "namespaceURI", function () { return st(this).ns; });
ElementProto.setAttribute = function (name, value) {
  var s = st(this);
  s.attrs.set(attrName(s, name), String(value));
};
ElementProto.getAttribute = function (name) {
  var s = st(this);
  var n = attrName(s, name);
  return s.attrs.has(n) ? s.attrs.get(n) : null;
};
ElementProto.hasAttribute = function (name) { var s = st(this); return s.attrs.has(attrName(s, name)); };
ElementProto.removeAttribute = function (name) { var s = st(this); s.attrs.delete(attrName(s, name)); };
ElementProto.getBoundingClientRect = function () {
  return { left: 0, top: 0, width: 960, height: 300, right: 960, bottom: 300 };
};
ElementProto.focus = function () {
  var env = st(this).env;
  var prev = env.active;
  if (prev === this) { return; }
  env.active = this;
  if (prev) { fire(prev, "blur"); }
  fire(this, "focus");
};
ElementProto.blur = function () {
  var env = st(this).env;
  if (env.active !== this) { return; }
  env.active = null;
  fire(this, "blur");
};
ElementProto.click = function () {
  var s = st(this);
  var env = s.env;
  if (isHtml(s) && DISABLE_TAGS[s.tag] && s.attrs.has("disabled")) { return; }
  var checkable = isCheckable(s);
  var was = checkable ? getChecked(this) : false;
  var radio = checkable && inputType(s) === "radio";
  var prevRadio = [];
  if (radio) {
    var name = s.attrs.get("name");
    walk(rootOf(this), function (n) {
      var o = st(n);
      if (htmlTag(o, "input") && inputType(o) === "radio" && name && o.attrs.get("name") === name) {
        prevRadio.push([n, getChecked(n)]);
      }
    });
    if (!prevRadio.length) { prevRadio.push([this, was]); }
    setChecked(this, true);
  } else if (checkable) {
    setChecked(this, !was);
  }
  var ok = fire(this, "click");
  if (checkable) {
    if (!ok) {
      if (radio) { prevRadio.forEach(function (p) { st(p[0]).checked = p[1]; }); }
      else { setChecked(this, was); }
      return;
    }
    if (getChecked(this) !== was) {
      fire(this, "input");
      fire(this, "change");
    }
    return;
  }
  if (!ok) { return; }
  if (htmlTag(s, "button") && inputType(s) === "submit") {
    var form = ancestorTag(this, "form");
    if (form && fire(form, "submit")) {
      env.errors.push(domError("FormSubmit", "form được gửi (trang sẽ tải lại) khi bấm nút không có type=button"));
    }
    return;
  }
  if (htmlTag(s, "a") && s.attrs.has("download")) {
    var href = s.attrs.has("href") ? s.attrs.get("href") : "";
    if (env.blobs.has(href)) {
      env.downloads.push({ name: s.attrs.get("download"), text: env.blobs.get(href) });
    }
  }
};

var idAcc = strReflect(null, "id");
def(ElementProto, "id", idAcc[0], idAcc[1]);
var hiddenAcc = boolReflect(null, "hidden");
def(ElementProto, "hidden", hiddenAcc[0], hiddenAcc[1]);
var disabledAcc = boolReflect(DISABLE_TAGS, "disabled");
def(ElementProto, "disabled", disabledAcc[0], disabledAcc[1]);
var nameAcc = strReflect(FORM_TAGS, "name");
def(ElementProto, "name", nameAcc[0], nameAcc[1]);
var hrefAcc = strReflect({ a: true }, "href");
def(ElementProto, "href", hrefAcc[0], hrefAcc[1]);
var downloadAcc = strReflect({ a: true }, "download");
def(ElementProto, "download", downloadAcc[0], downloadAcc[1]);

def(ElementProto, "type", function () {
  var s = st(this);
  if (htmlTag(s, "input") || htmlTag(s, "button")) { return inputType(s); }
  if (htmlTag(s, "select")) { return "select-one"; }
  return undefined;
}, function (v) {
  var s = st(this);
  if (!(htmlTag(s, "input") || htmlTag(s, "button"))) { throw unsupported("type", s); }
  s.attrs.set("type", String(v));
});

def(ElementProto, "value", function () {
  var s = st(this);
  if (!(isHtml(s) && VALUE_TAGS[s.tag])) { return undefined; }
  if (s.tag === "option") { return optionValue(this); }
  if (s.tag === "button" || isCheckable(s)) {
    return s.attrs.has("value") ? s.attrs.get("value") : (s.tag === "button" ? "" : "on");
  }
  if (s.value !== undefined) { return s.value; }
  return sanitize(s, s.attrs.has("value") ? s.attrs.get("value") : "");
}, function (v) {
  var s = st(this);
  if (!(isHtml(s) && VALUE_TAGS[s.tag])) { throw unsupported("value", s); }
  var text = v === null || v === undefined ? "" : String(v);
  if (s.tag === "option" || s.tag === "button" || isCheckable(s)) { s.attrs.set("value", text); return; }
  s.value = sanitize(s, text);
});

def(ElementProto, "checked", function () {
  var s = st(this);
  return htmlTag(s, "input") ? getChecked(this) : undefined;
}, function (v) {
  var s = st(this);
  if (!htmlTag(s, "input")) { throw unsupported("checked", s); }
  setChecked(this, v);
});

def(ElementProto, "selected", function () {
  var s = st(this);
  if (!htmlTag(s, "option")) { return undefined; }
  var sel = ownerSelect(this);
  return sel ? optionsOf(sel)[selectedIndexOf(sel)] === this : explicitSelected(this);
}, function (v) {
  var s = st(this);
  if (!htmlTag(s, "option")) { throw unsupported("selected", s); }
  var sel = ownerSelect(this);
  if (sel && v) {
    setSelectedIndex(sel, optionsOf(sel).indexOf(this));
  } else {
    s.selected = !!v;
  }
});

var SelectProto = Object.create(ElementProto);
def(SelectProto, "options", function () { return optionsOf(this); });
def(SelectProto, "selectedIndex", function () { return selectedIndexOf(this); }, function (v) {
  setSelectedIndex(this, Math.trunc(Number(v)));
});
def(SelectProto, "value", function () {
  var opts = optionsOf(this);
  var i = selectedIndexOf(this);
  return i < 0 ? "" : optionValue(opts[i]);
}, function (v) {
  var text = v === null || v === undefined ? "" : String(v);
  var opts = optionsOf(this);
  var idx = -1;
  for (var i = 0; i < opts.length; i++) { if (optionValue(opts[i]) === text) { idx = i; break; } }
  setSelectedIndex(this, idx);
});

var TAG_RE = /^[A-Za-z][A-Za-z0-9-]*$/;

function makeElement(env, ns, tag) {
  var t = String(tag);
  if (!TAG_RE.test(t)) { throw domError("InvalidCharacterError", "tên thẻ không hợp lệ: " + t); }
  var local = ns === HTML_NS ? t.toLowerCase() : t;
  var node = Object.create(ns === HTML_NS && local === "select" ? SelectProto : ElementProto);
  var s = newState(env, "element");
  s.ns = ns;
  s.tag = local;
  s.attrs = new Map();
  S.set(node, s);
  return Object.preventExtensions(node);
}

function makeFragment(env) {
  var f = Object.create(FragmentProto);
  S.set(f, newState(env, "fragment"));
  return Object.preventExtensions(f);
}

/* ------------------------------------------------------------------ */
/* Document                                                           */
/* ------------------------------------------------------------------ */

var DocProto = {};
DocProto.getElementById = function (id) {
  var want = String(id);
  var body = st(this).env.body;
  if (st(body).attrs.get("id") === want) { return body; }
  var found = null;
  walk(body, function (n) {
    if (st(n).attrs.get("id") === want) { found = n; return true; }
    return false;
  });
  return found;
};
DocProto.createElement = function (tag) { return makeElement(st(this).env, HTML_NS, tag); };
DocProto.createElementNS = function (ns, tag) {
  return makeElement(st(this).env, ns === null || ns === undefined ? "" : String(ns), tag);
};
DocProto.createDocumentFragment = function () { return makeFragment(st(this).env); };
def(DocProto, "body", function () { return st(this).env.body; });
def(DocProto, "readyState", function () { return "complete"; });
def(DocProto, "activeElement", function () { var env = st(this).env; return env.active || env.body; });
DocProto.addEventListener = addListener;
DocProto.removeEventListener = removeListener;

/* ------------------------------------------------------------------ */
/* Dựng từ cây JSON và serialize                                      */
/* ------------------------------------------------------------------ */

function build(env, json) {
  if (!json || typeof json !== "object") { throw new TypeError("nút cây JSON không hợp lệ"); }
  if (typeof json.tag !== "string") { return makeText(env, typeof json.text === "string" ? json.text : ""); }
  var node = makeElement(env, json.ns === "svg" ? SVG_NS : HTML_NS, json.tag);
  var s = st(node);
  var attrs = json.attrs || {};
  Object.keys(attrs).forEach(function (k) {
    s.attrs.set(attrName(s, k), attrs[k] === null || attrs[k] === undefined ? "" : String(attrs[k]));
  });
  var kids = Array.isArray(json.children) ? json.children : [];
  kids.forEach(function (c) { insertBefore.call(node, build(env, c), null); });
  if (!kids.length && typeof json.text === "string" && json.text !== "") {
    insertBefore.call(node, makeText(env, json.text), null);
  }
  return node;
}

function serialize(node) {
  var s = st(node);
  if (s.kind === "text") { return { text: s.data }; }
  var attrs = {};
  s.attrs.forEach(function (v, k) { attrs[k] = v; });
  var allText = true;
  var children = s.children.map(function (c) {
    if (st(c).kind !== "text") { allText = false; }
    return serialize(c);
  });
  var out = {
    tag: s.tag,
    ns: s.ns === SVG_NS ? "svg" : "html",
    attrs: attrs,
    children: children,
    text: allText ? textOf(node) : null
  };
  if (htmlTag(s, "input")) { out.props = { value: node.value, checked: getChecked(node) }; }
  else if (htmlTag(s, "select")) { out.props = { value: node.value, selectedIndex: selectedIndexOf(node) }; }
  else if (htmlTag(s, "option")) { out.props = { selected: node.selected }; }
  return out;
}

/* ------------------------------------------------------------------ */
/* Global: Blob, URL, hẹn giờ                                         */
/* ------------------------------------------------------------------ */

function makeEnvironment(tree) {
  var env = {
    document: null, body: null, active: null, errors: [], downloads: [],
    blobs: new Map(), blobSeq: 0, timers: [], timerSeq: 0, now: 0
  };
  var doc = Object.create(DocProto);
  S.set(doc, { env: env, kind: "document", listeners: Object.create(null), parent: null, children: [] });
  Object.preventExtensions(doc);
  env.document = doc;
  var body = build(env, tree);
  if (st(body).kind !== "element") { throw new TypeError("gốc cây phải là phần tử body"); }
  env.body = body;

  var BlobProto = {};
  function Blob(parts, options) {
    if (!(this instanceof Blob)) { throw new TypeError("Blob phải gọi bằng new"); }
    var text = Array.isArray(parts) ? parts.map(function (p) { return String(p); }).join("") : "";
    S.set(this, { kind: "blob", text: text, type: options && options.type ? String(options.type) : "" });
    Object.preventExtensions(this);
  }
  Blob.prototype = BlobProto;
  def(BlobProto, "size", function () { return st(this).text.length; });
  def(BlobProto, "type", function () { return st(this).type; });

  var URL = Object.freeze({
    createObjectURL: function (blob) {
      var b = S.get(blob);
      if (!b || b.kind !== "blob") { throw new TypeError("createObjectURL cần Blob"); }
      env.blobSeq += 1;
      var url = "blob:stub/" + env.blobSeq;
      env.blobs.set(url, b.text);
      return url;
    },
    revokeObjectURL: function (url) { env.blobs.delete(String(url)); }
  });

  function setTimeoutStub(fn, delay) {
    if (typeof fn !== "function") { throw new TypeError("setTimeout chỉ nhận hàm"); }
    var args = Array.prototype.slice.call(arguments, 2);
    var d = Number(delay);
    env.timerSeq += 1;
    env.timers.push({ id: env.timerSeq, due: env.now + (isFinite(d) && d > 0 ? d : 0), fn: fn, args: args });
    return env.timerSeq;
  }

  function clearTimeoutStub(id) {
    for (var i = 0; i < env.timers.length; i++) {
      if (env.timers[i].id === id) { env.timers.splice(i, 1); return; }
    }
  }

  function flush() {
    var runs = 0;
    while (env.timers.length) {
      if (++runs > MAX_TIMER_RUNS) {
        env.errors.push(new RangeError("flush: quá " + MAX_TIMER_RUNS + " lần hẹn giờ"));
        env.timers = [];
        return;
      }
      var best = 0;
      for (var i = 1; i < env.timers.length; i++) {
        var a = env.timers[i], b = env.timers[best];
        if (a.due < b.due || (a.due === b.due && a.id < b.id)) { best = i; }
      }
      var t = env.timers.splice(best, 1)[0];
      env.now = Math.max(env.now, t.due);
      try {
        t.fn.apply(null, t.args);
      } catch (err) {
        env.errors.push(err);
      }
    }
  }

  return {
    document: doc,
    Blob: Blob,
    URL: URL,
    setTimeout: setTimeoutStub,
    clearTimeout: clearTimeoutStub,
    flush: flush,
    fire: fire,
    downloads: env.downloads,
    errors: env.errors
  };
}

function makeDocument(tree) { return makeEnvironment(tree).document; }

module.exports = {
  SVG_NS: SVG_NS,
  makeDocument: makeDocument,
  makeEnvironment: makeEnvironment,
  serialize: serialize
};
