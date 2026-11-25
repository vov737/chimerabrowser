"""
JS-слой DOM Level 0 + Level 1 (Core + HTML) поверх нативных примитивов js/dom.pyx.

Выполняется ОДИН раз на Engine, ПОСЛЕ js/webapi.PRELUDE (нужны Event/EventTarget/location),
из WebGlobals.install(). Нативная часть (dom.pyx) даёт общий прототип узлов с минимальным
набором примитивов (appendChild/insertBefore/getAttribute/..., __attrNames, __data, __setData,
__id, __setInner, __qs/__qsa/__matches); всё остальное — здесь, на JS: так проще расширять
и не нужно пересобирать Cython при каждом новом свойстве DOM.

Что реализовано (см. список ниже в самом коде):
  Node:      nodeType/nodeName/nodeValue/textContent, parent/child/sibling-навигация, attributes,
             insertBefore/replaceChild/removeChild/appendChild (с DocumentFragment), cloneNode,
             contains, normalize, hasAttributes, isConnected, getRootNode
  CharData:  data/length/substringData/appendData/insertData/deleteData/replaceData/splitText
  Element:   tagName, get/set/removeAttribute(+Node), getElementsBy*, children/*ElementChild/*ElementSibling,
             id/className/title/lang/dir, style (CSSStyleDeclaration), classList, dataset,
             innerHTML/outerHTML/innerText, insertAdjacentHTML, append/prepend/before/after/remove/replaceWith,
             querySelector(All)/matches/closest, события (addEventListener со всплытием), click/focus/blur,
             HTML-свойства: href/src/alt/name/value/type/target/rel/action/method/checked/disabled/...
  Document:  documentElement/head/body/title/URL/domain/referrer/cookie/forms/images/links/anchors/
             scripts/all, getElementsBy*, createTextNode/Comment/DocumentFragment/Attribute/Event,
             querySelector(All), write/writeln/open/close, implementation, defaultView, ...
  Window:    Node/Element/HTMLElement/Text/... (instanceof), URL, URLSearchParams, Image, history,
             localStorage/sessionStorage, getComputedStyle, matchMedia-совместимые заглушки наблюдателей.
Чего НЕТ (отдельные подсистемы, не DOM Level 0/1): XMLHttpRequest/fetch, Canvas, WebSocket.
"""
# Vibecoded with Claude Sonnet 5.5 on High effort

SHIM_JS = r"""
(function (global) {
"use strict";
var doc = global.document;
if (!doc || typeof doc.createElement !== 'function') return;

// Прототип всех узлов — берём у свежесозданного (отсоединённого) элемента.
var P = Object.getPrototypeOf(doc.createElement('div'));
var ORIGIN = global.__chimeraEvents && global.__chimeraEvents.ORIGIN;
try { delete global.__chimeraEvents; } catch (e) {}

function report(e) { try { console.error('Uncaught ' + (e && e.stack ? e.stack : e)); } catch (_) {} }
function method(o, name, fn) { Object.defineProperty(o, name, { value: fn, writable: true, configurable: true, enumerable: false }); }
function accessor(o, name, get, set) { Object.defineProperty(o, name, { get: get, set: set, configurable: true, enumerable: false }); }
function isEl(n) { return !!n && n.nodeType === 1; }
function lc(s) { return String(s).toLowerCase(); }
function idOf(n) { return typeof n.__id === 'function' ? n.__id() : null; }
function same(a, b) { if (a === b) return true; if (!a || !b) return false; var x = idOf(a), y = idOf(b); return x !== null && x === y; }

// ------------------------------------------------------------------ //
// Константы и конструкторы-«тестеры» для instanceof
// ------------------------------------------------------------------ //
var CONSTS = { ELEMENT_NODE: 1, ATTRIBUTE_NODE: 2, TEXT_NODE: 3, CDATA_SECTION_NODE: 4, ENTITY_REFERENCE_NODE: 5,
  ENTITY_NODE: 6, PROCESSING_INSTRUCTION_NODE: 7, COMMENT_NODE: 8, DOCUMENT_NODE: 9, DOCUMENT_TYPE_NODE: 10,
  DOCUMENT_FRAGMENT_NODE: 11, NOTATION_NODE: 12 };
function Node() { throw new TypeError('Illegal constructor'); }
Node.prototype = P;
method(P, 'constructor', Node);
Object.keys(CONSTS).forEach(function (k) {
  Object.defineProperty(Node, k, { value: CONSTS[k] });
  Object.defineProperty(P, k, { value: CONSTS[k] });
});
function brand(name, test) {
  var C = function () { throw new TypeError('Illegal constructor'); };
  Object.defineProperty(C, 'name', { value: name });
  Object.defineProperty(C, Symbol.hasInstance, { value: test });
  Object.defineProperty(global, name, { value: C, writable: true, configurable: true });
  return C;
}
Object.defineProperty(global, 'Node', { value: Node, writable: true, configurable: true });
brand('Element', function (x) { return !!x && x.nodeType === 1; });
brand('HTMLElement', function (x) { return !!x && x.nodeType === 1; });
brand('Text', function (x) { return !!x && x.nodeType === 3; });
brand('Comment', function (x) { return !!x && x.nodeType === 8; });
brand('CharacterData', function (x) { return !!x && (x.nodeType === 3 || x.nodeType === 8); });
brand('DocumentFragment', function (x) { return !!x && x.nodeType === 11; });
brand('Document', function (x) { return x === doc; });
brand('HTMLDocument', function (x) { return x === doc; });
brand('Attr', function (x) { return !!x && x.nodeType === 2; });
['HTMLAnchorElement:a', 'HTMLImageElement:img', 'HTMLFormElement:form', 'HTMLInputElement:input',
 'HTMLDivElement:div', 'HTMLSpanElement:span', 'HTMLScriptElement:script', 'HTMLBodyElement:body',
 'HTMLButtonElement:button', 'HTMLSelectElement:select', 'HTMLTextAreaElement:textarea',
 'HTMLLinkElement:link', 'HTMLStyleElement:style', 'HTMLIFrameElement:iframe', 'HTMLTableElement:table',
 'HTMLParagraphElement:p', 'HTMLHeadElement:head', 'HTMLHtmlElement:html', 'HTMLLabelElement:label'
].forEach(function (pair) {
  var parts = pair.split(':'), tag = parts[1];
  brand(parts[0], function (x) { return !!x && x.nodeType === 1 && x.tagName.toLowerCase() === tag; });
});

// ------------------------------------------------------------------ //
// Node
// ------------------------------------------------------------------ //
function isCharData(n) { var t = n.nodeType; return t === 3 || t === 8; }
accessor(P, 'nodeValue', function () { return isCharData(this) ? this.__data() : null; },
  function (v) { if (isCharData(this)) this.__setData(v == null ? '' : String(v)); });
accessor(P, 'data', function () { return isCharData(this) ? this.__data() : undefined; },
  function (v) { if (isCharData(this)) this.__setData(v == null ? '' : String(v)); });
accessor(P, 'length', function () { return isCharData(this) ? this.__data().length : undefined; });

function textOf(n) {
  var t = n.nodeType;
  if (t === 3) return n.__data();
  if (t === 8) return '';
  var s = '', c = n.firstChild;
  while (c) {
    var ct = c.nodeType;
    if (ct === 3) s += c.__data(); else if (ct === 1 || ct === 11) s += textOf(c);
    c = c.nextSibling;
  }
  return s;
}
function removeAll(n) { while (n.firstChild) n.removeChild(n.firstChild); }
accessor(P, 'textContent', function () { return this.nodeType === 9 ? null : textOf(this); },
  function (v) {
    if (isCharData(this)) { this.__setData(v == null ? '' : String(v)); return; }
    removeAll(this);
    v = v == null ? '' : String(v);
    if (v) this.appendChild(doc.createTextNode(v));
  });
accessor(P, 'innerText', function () { return textOf(this); }, function (v) { this.textContent = v; });

// Вставка с поддержкой DocumentFragment и строк
var nAppend = P.appendChild, nInsert = P.insertBefore, nReplace = P.replaceChild;
function toNode(x) { return (x !== null && typeof x === 'object' && typeof x.nodeType === 'number') ? x : doc.createTextNode(String(x)); }
method(P, 'appendChild', function (c) {
  if (c && c.nodeType === 11) { while (c.firstChild) nAppend.call(this, c.firstChild); return c; }
  return nAppend.call(this, c);
});
method(P, 'insertBefore', function (c, ref) {
  ref = ref || null;
  if (c && c.nodeType === 11) { while (c.firstChild) nInsert.call(this, c.firstChild, ref); return c; }
  return nInsert.call(this, c, ref);
});
method(P, 'replaceChild', function (n, o) {
  if (n && n.nodeType === 11) {
    while (n.firstChild) nInsert.call(this, n.firstChild, o);
    this.removeChild(o);
    return o;
  }
  return nReplace.call(this, n, o);
});

method(P, 'contains', function (o) { while (o) { if (same(o, this)) return true; o = o.parentNode; } return false; });
method(P, 'isSameNode', function (o) { return same(this, o); });
method(P, 'isEqualNode', function (o) { return !!o && o.nodeType === this.nodeType && this.nodeName === o.nodeName && this.outerHTML === o.outerHTML; });
method(P, 'hasAttributes', function () { return this.nodeType === 1 && this.__attrNames().length > 0; });
method(P, 'getRootNode', function () { var n = this; while (n.parentNode) n = n.parentNode; return n === doc.__root() ? doc : n; });
accessor(P, 'isConnected', function () { var n = this; while (n.parentNode) n = n.parentNode; return n === doc.__root() || same(n, doc.__root()); });
accessor(P, 'parentElement', function () { var p = this.parentNode; return p && p.nodeType === 1 ? p : null; });
accessor(P, 'baseURI', function () { return doc.baseURI; });
method(P, 'normalize', function () {
  var c = this.firstChild;
  while (c) {
    var next = c.nextSibling;
    if (c.nodeType === 3) {
      if (c.__data() === '') this.removeChild(c);
      else while (next && next.nodeType === 3) {
        c.__setData(c.__data() + next.__data());
        var nn = next.nextSibling; this.removeChild(next); next = nn;
      }
    } else if (c.nodeType === 1) c.normalize();
    c = next;
  }
});
// CharacterData / Text
method(P, 'substringData', function (o, n) { return this.__data().substring(o, o + n); });
method(P, 'appendData', function (s) { this.__setData(this.__data() + String(s)); });
method(P, 'insertData', function (o, s) { var d = this.__data(); this.__setData(d.slice(0, o) + String(s) + d.slice(o)); });
method(P, 'deleteData', function (o, n) { var d = this.__data(); this.__setData(d.slice(0, o) + d.slice(o + n)); });
method(P, 'replaceData', function (o, n, s) { var d = this.__data(); this.__setData(d.slice(0, o) + String(s) + d.slice(o + n)); });
method(P, 'splitText', function (o) {
  var d = this.__data(), n = doc.createTextNode(d.slice(o));
  this.__setData(d.slice(0, o));
  if (this.parentNode) this.parentNode.insertBefore(n, this.nextSibling);
  return n;
});
accessor(P, 'wholeText', function () { return isCharData(this) ? this.__data() : undefined; });

// ------------------------------------------------------------------ //
// Атрибуты (Attr / NamedNodeMap)
// ------------------------------------------------------------------ //
function makeAttr(owner, name) {
  var a = { nodeType: 2, nodeName: name, name: name, specified: true, ownerElement: owner };
  Object.defineProperty(a, 'value', { get: function () { var v = owner.getAttribute(name); return v === null ? '' : v; },
    set: function (v) { owner.setAttribute(name, String(v)); }, enumerable: true });
  Object.defineProperty(a, 'nodeValue', { get: function () { return a.value; }, set: function (v) { a.value = v; } });
  Object.defineProperty(a, 'textContent', { get: function () { return a.value; }, set: function (v) { a.value = v; } });
  return a;
}
accessor(P, 'attributes', function () {
  if (this.nodeType !== 1) return null;
  var self = this, arr = this.__attrNames().map(function (n) { return makeAttr(self, n); });
  method(arr, 'item', function (i) { return arr[i] || null; });
  method(arr, 'getNamedItem', function (n) { n = lc(n); for (var i = 0; i < arr.length; i++) if (arr[i].name === n) return arr[i]; return null; });
  method(arr, 'removeNamedItem', function (n) { var a = arr.getNamedItem(n); self.removeAttribute(n); return a; });
  method(arr, 'setNamedItem', function (a) { return self.setAttributeNode(a); });
  return arr;
});
method(P, 'getAttributeNode', function (n) { n = lc(n); return this.hasAttribute(n) ? makeAttr(this, n) : null; });
method(P, 'setAttributeNode', function (a) { var old = this.getAttributeNode(a.name); this.setAttribute(a.name, a.value); return old; });
method(P, 'removeAttributeNode', function (a) { this.removeAttribute(a.name); return a; });
method(P, 'getAttributeNames', function () { return this.__attrNames(); });
method(P, 'toggleAttribute', function (n, force) {
  var has = this.hasAttribute(n), want = force === undefined ? !has : !!force;
  if (want && !has) this.setAttribute(n, ''); else if (!want && has) this.removeAttribute(n);
  return want;
});
doc.createAttribute = function (name) { return { nodeType: 2, nodeName: lc(name), name: lc(name), value: '', specified: true, ownerElement: null }; };

// ------------------------------------------------------------------ //
// Обход / коллекции
// ------------------------------------------------------------------ //
function collect(root, pred, out) {
  var c = root.firstChild;
  while (c) {
    if (c.nodeType === 1) { if (pred(c)) out.push(c); collect(c, pred, out); }
    c = c.nextSibling;
  }
  return out;
}
function listOf(arr) {
  method(arr, 'item', function (i) { return arr[i] || null; });
  method(arr, 'namedItem', function (n) {
    for (var i = 0; i < arr.length; i++) if (arr[i].getAttribute('id') === n || arr[i].getAttribute('name') === n) return arr[i];
    return null;
  });
  return arr;
}
function tagPred(n) { n = lc(n); return function (e) { return n === '*' || e.tagName.toLowerCase() === n; }; }
function classPred(names) {
  var want = String(names).split(/\s+/).filter(Boolean);
  return function (e) {
    var have = (e.getAttribute('class') || '').split(/\s+/);
    return want.length > 0 && want.every(function (w) { return have.indexOf(w) >= 0; });
  };
}
method(P, 'getElementsByTagName', function (n) { return listOf(collect(this, tagPred(n), [])); });
method(P, 'getElementsByTagNameNS', function (ns, n) { return listOf(collect(this, tagPred(n), [])); });
method(P, 'getElementsByClassName', function (c) { return listOf(collect(this, classPred(c), [])); });
accessor(P, 'children', function () {
  var out = [], c = this.firstChild;
  while (c) { if (c.nodeType === 1) out.push(c); c = c.nextSibling; }
  return listOf(out);
});
accessor(P, 'childElementCount', function () { return this.children.length; });
accessor(P, 'firstElementChild', function () { var c = this.firstChild; while (c && c.nodeType !== 1) c = c.nextSibling; return c || null; });
accessor(P, 'lastElementChild', function () { var c = this.lastChild; while (c && c.nodeType !== 1) c = c.previousSibling; return c || null; });
accessor(P, 'nextElementSibling', function () { var c = this.nextSibling; while (c && c.nodeType !== 1) c = c.nextSibling; return c || null; });
accessor(P, 'previousElementSibling', function () { var c = this.previousSibling; while (c && c.nodeType !== 1) c = c.previousSibling; return c || null; });

// ParentNode / ChildNode (не Level 1, но без них ломается много кода)
method(P, 'append', function () { for (var i = 0; i < arguments.length; i++) this.appendChild(toNode(arguments[i])); });
method(P, 'prepend', function () {
  var first = this.firstChild;
  for (var i = 0; i < arguments.length; i++) this.insertBefore(toNode(arguments[i]), first);
});
method(P, 'remove', function () { if (this.parentNode) this.parentNode.removeChild(this); });
method(P, 'before', function () { var p = this.parentNode; if (!p) return; for (var i = 0; i < arguments.length; i++) p.insertBefore(toNode(arguments[i]), this); });
method(P, 'after', function () {
  var p = this.parentNode; if (!p) return; var ref = this.nextSibling;
  for (var i = 0; i < arguments.length; i++) p.insertBefore(toNode(arguments[i]), ref);
});
method(P, 'replaceWith', function () {
  var p = this.parentNode; if (!p) return;
  for (var i = 0; i < arguments.length; i++) p.insertBefore(toNode(arguments[i]), this);
  p.removeChild(this);
});
method(P, 'replaceChildren', function () { removeAll(this); this.append.apply(this, arguments); });

// Селекторы — нативный матчер каскада (те же селекторы, что понимает CSS)
method(P, 'querySelector', function (s) { return this.__qs(String(s)); });
method(P, 'querySelectorAll', function (s) { return listOf(this.__qsa(String(s))); });
method(P, 'matches', function (s) { return this.nodeType === 1 && this.__matches(String(s)); });
method(P, 'webkitMatchesSelector', P.matches);
method(P, 'msMatchesSelector', P.matches);
method(P, 'closest', function (s) { var n = this; while (n && n.nodeType === 1) { if (n.__matches(String(s))) return n; n = n.parentNode; } return null; });

// ------------------------------------------------------------------ //
// innerHTML / outerHTML
// ------------------------------------------------------------------ //
var VOID = { area: 1, base: 1, br: 1, col: 1, embed: 1, hr: 1, img: 1, input: 1, link: 1, meta: 1, param: 1, source: 1, track: 1, wbr: 1 };
var RAW = { script: 1, style: 1 };
function escText(s) { return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }
function escAttr(s) { return s.replace(/&/g, '&amp;').replace(/"/g, '&quot;'); }
function ser(n) {
  switch (n.nodeType) {
    case 3: { var p = n.parentNode; return p && p.nodeType === 1 && RAW[p.tagName.toLowerCase()] ? n.__data() : escText(n.__data()); }
    case 8: return '<!--' + n.__data() + '-->';
    case 11: return serKids(n);
    case 1: {
      var t = n.tagName.toLowerCase(), s = '<' + t;
      n.__attrNames().forEach(function (a) { s += ' ' + a + '="' + escAttr(n.getAttribute(a) || '') + '"'; });
      s += '>';
      return VOID[t] ? s : s + serKids(n) + '</' + t + '>';
    }
  }
  return '';
}
function serKids(n) { var s = '', c = n.firstChild; while (c) { s += ser(c); c = c.nextSibling; } return s; }
accessor(P, 'innerHTML', function () { return this.nodeType === 1 || this.nodeType === 11 ? serKids(this) : undefined; },
  function (v) { if (this.nodeType === 1 || this.nodeType === 11) this.__setInner(v == null ? '' : String(v), false); });
accessor(P, 'outerHTML', function () { return this.nodeType === 1 ? ser(this) : undefined; },
  function (v) {
    var p = this.parentNode; if (!p) return;
    var holder = doc.createElement('div'); holder.__setInner(String(v), false);
    while (holder.firstChild) p.insertBefore(holder.firstChild, this);
    p.removeChild(this);
  });
method(P, 'insertAdjacentHTML', function (pos, html) {
  var holder = doc.createElement('div'); holder.__setInner(String(html), false);
  var frag = doc.createDocumentFragment();
  while (holder.firstChild) frag.appendChild(holder.firstChild);
  pos = lc(pos);
  if (pos === 'beforeend') this.appendChild(frag);
  else if (pos === 'afterbegin') this.insertBefore(frag, this.firstChild);
  else if (pos === 'beforebegin' && this.parentNode) this.parentNode.insertBefore(frag, this);
  else if (pos === 'afterend' && this.parentNode) this.parentNode.insertBefore(frag, this.nextSibling);
});
method(P, 'insertAdjacentElement', function (pos, el) {
  pos = lc(pos);
  if (pos === 'beforeend') this.appendChild(el);
  else if (pos === 'afterbegin') this.insertBefore(el, this.firstChild);
  else if (pos === 'beforebegin' && this.parentNode) this.parentNode.insertBefore(el, this);
  else if (pos === 'afterend' && this.parentNode) this.parentNode.insertBefore(el, this.nextSibling);
  return el;
});
method(P, 'insertAdjacentText', function (pos, text) { this.insertAdjacentElement(pos, doc.createTextNode(String(text))); });

// ------------------------------------------------------------------ //
// Рефлексия HTML-атрибутов (DOM Level 1 HTML) и URL
// ------------------------------------------------------------------ //
function parseURL(u) {
  var m = /^([a-zA-Z][a-zA-Z0-9+.\-]*:)?(\/\/(?:([^\/?#@]*)@)?([^\/?#:]*)(?::(\d*))?)?([^?#]*)(\?[^#]*)?(#.*)?$/.exec(u);
  if (!m) return null;
  return { protocol: m[1] || '', hasAuthority: !!m[2], auth: m[3] || '', hostname: m[4] || '', port: m[5] || '',
           pathname: m[6] || '', search: m[7] || '', hash: m[8] || '' };
}
function removeDots(path) {
  var segs = path.split('/'), out = [], last = segs.length - 1;
  for (var i = 0; i <= last; i++) {
    var s = segs[i];
    if (s === '.') { if (i === last) out.push(''); }
    else if (s === '..') { if (out.length > 1) out.pop(); if (i === last) out.push(''); }
    else out.push(s);
  }
  return out.join('/');
}
function compose(p) {
  return p.protocol + (p.hasAuthority ? '//' + (p.auth ? p.auth + '@' : '') + p.hostname + (p.port ? ':' + p.port : '') : '') + p.pathname + p.search + p.hash;
}
function resolveURL(ref, base) {
  ref = String(ref).trim();
  var r = parseURL(ref), b = parseURL(base);
  if (!r) return ref;
  if (r.protocol) { if (r.hasAuthority && !r.pathname) r.pathname = '/'; r.pathname = removeDots(r.pathname); return compose(r); }
  if (!b) return ref;
  var t = { protocol: b.protocol, hasAuthority: b.hasAuthority, auth: b.auth, hostname: b.hostname, port: b.port, pathname: '', search: '', hash: r.hash };
  if (r.hasAuthority) { t.auth = r.auth; t.hostname = r.hostname; t.port = r.port; t.pathname = removeDots(r.pathname); t.search = r.search; }
  else if (r.pathname === '') { t.pathname = b.pathname; t.search = r.search || (ref.charAt(0) === '?' ? '' : b.search); }
  else {
    if (r.pathname.charAt(0) === '/') t.pathname = removeDots(r.pathname);
    else {
      var dir = b.pathname.slice(0, b.pathname.lastIndexOf('/') + 1) || (b.hasAuthority ? '/' : '');
      t.pathname = removeDots(dir + r.pathname);
    }
    t.search = r.search;
  }
  return compose(t);
}
var DEFAULT_PORTS = { 'http:': '80', 'https:': '443', 'ftp:': '21' };

function URLSearchParams(init) {
  var list = [], self = this;
  function parse(s) {
    s = String(s); if (s.charAt(0) === '?') s = s.slice(1);
    s.split('&').forEach(function (kv) {
      if (!kv) return;
      var i = kv.indexOf('='), k = i < 0 ? kv : kv.slice(0, i), v = i < 0 ? '' : kv.slice(i + 1);
      try { list.push([decodeURIComponent(k.replace(/\+/g, ' ')), decodeURIComponent(v.replace(/\+/g, ' '))]); } catch (e) { list.push([k, v]); }
    });
  }
  if (typeof init === 'string') parse(init);
  else if (init && typeof init === 'object') {
    if (Array.isArray(init)) init.forEach(function (p) { list.push([String(p[0]), String(p[1])]); });
    else Object.keys(init).forEach(function (k) { list.push([k, String(init[k])]); });
  }
  method(this, '_list', list);
  method(this, '_onchange', null);
  function changed() { if (typeof self._onchange === 'function') self._onchange(); }
  method(this, 'append', function (k, v) { list.push([String(k), String(v)]); changed(); });
  method(this, 'delete', function (k) { for (var i = list.length - 1; i >= 0; i--) if (list[i][0] === k) list.splice(i, 1); changed(); });
  method(this, 'get', function (k) { for (var i = 0; i < list.length; i++) if (list[i][0] === k) return list[i][1]; return null; });
  method(this, 'getAll', function (k) { return list.filter(function (p) { return p[0] === k; }).map(function (p) { return p[1]; }); });
  method(this, 'has', function (k) { return list.some(function (p) { return p[0] === k; }); });
  method(this, 'set', function (k, v) {
    k = String(k); v = String(v);
    for (var i = 0; i < list.length; i++) if (list[i][0] === k) { list[i][1] = v; for (var j = list.length - 1; j > i; j--) if (list[j][0] === k) list.splice(j, 1); changed(); return; }
    list.push([k, v]); changed();
  });
  method(this, 'sort', function () { list.sort(function (a, b) { return a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0; }); changed(); });
  method(this, 'forEach', function (fn, thisArg) { list.slice().forEach(function (p) { fn.call(thisArg, p[1], p[0], self); }); });
  method(this, 'keys', function () { return list.map(function (p) { return p[0]; })[Symbol.iterator](); });
  method(this, 'values', function () { return list.map(function (p) { return p[1]; })[Symbol.iterator](); });
  method(this, 'entries', function () { return list.map(function (p) { return [p[0], p[1]]; })[Symbol.iterator](); });
  method(this, Symbol.iterator, this.entries);
  method(this, 'toString', function () {
    return list.map(function (p) { return encodeURIComponent(p[0]) + '=' + encodeURIComponent(p[1]); }).join('&');
  });
}
function URL(href, base) {
  if (!(this instanceof URL)) throw new TypeError("Failed to construct 'URL': Please use the 'new' operator");
  var abs = base !== undefined ? resolveURL(String(href), String(base)) : String(href).trim();
  var p = parseURL(abs);
  if (!p || !p.protocol) throw new TypeError("Failed to construct 'URL': Invalid URL");
  var port = DEFAULT_PORTS[p.protocol] === p.port ? '' : p.port;
  this.protocol = lc(p.protocol); this.username = ''; this.password = '';
  if (p.auth) { var ai = p.auth.indexOf(':'); this.username = ai < 0 ? p.auth : p.auth.slice(0, ai); this.password = ai < 0 ? '' : p.auth.slice(ai + 1); }
  this.hostname = lc(p.hostname); this.port = port;
  this.host = this.hostname + (port ? ':' + port : '');
  this.pathname = p.hasAuthority && !p.pathname ? '/' : removeDots(p.pathname);
  this.search = p.search === '?' ? '' : p.search; this.hash = p.hash === '#' ? '' : p.hash;
  this.origin = p.hasAuthority ? this.protocol + '//' + this.host : 'null';
  this.href = this.protocol + (p.hasAuthority ? '//' + (p.auth ? p.auth + '@' : '') + this.host : '') + this.pathname + this.search + this.hash;
  var sp = new URLSearchParams(this.search), self = this;
  sp._onchange = function () { var q = sp.toString(); self.search = q ? '?' + q : ''; self.href = self.href.replace(/(\?[^#]*)?(#.*)?$/, self.search + self.hash); };
  this.searchParams = sp;
}
method(URL.prototype, 'toString', function () { return this.href; });
method(URL.prototype, 'toJSON', function () { return this.href; });
URL.canParse = function (h, b) { try { new URL(h, b); return true; } catch (e) { return false; } };
Object.defineProperty(global, 'URL', { value: URL, writable: true, configurable: true });
Object.defineProperty(global, 'URLSearchParams', { value: URLSearchParams, writable: true, configurable: true });

function baseURI() {
  var base = doc.getElementsByTagName('base')[0];
  var loc = String(global.location && global.location.href || 'about:blank');
  return base && base.getAttribute('href') ? resolveURL(base.getAttribute('href'), loc) : loc;
}
accessor(doc, 'baseURI', baseURI);
function urlProp(el, attr) { var v = el.getAttribute(attr); return v === null ? '' : resolveURL(v, baseURI()); }

function reflect(name, attr, tags, kind) {
  accessor(P, name, function () {
    if (this.nodeType !== 1) return undefined;
    if (tags && tags.indexOf(this.tagName.toLowerCase()) < 0) return undefined;
    if (kind === 'url') return urlProp(this, attr);
    if (kind === 'bool') return this.hasAttribute(attr);
    if (kind === 'int') { var n = parseInt(this.getAttribute(attr), 10); return isNaN(n) ? 0 : n; }
    var v = this.getAttribute(attr); return v === null ? '' : v;
  }, function (v) {
    if (this.nodeType !== 1) return;
    if (kind === 'bool') { if (v) this.setAttribute(attr, ''); else this.removeAttribute(attr); }
    else this.setAttribute(attr, String(v));
  });
}
reflect('id', 'id'); reflect('className', 'class'); reflect('title', 'title'); reflect('lang', 'lang'); reflect('dir', 'dir');
reflect('href', 'href', ['a', 'area', 'link', 'base'], 'url');
reflect('src', 'src', ['img', 'script', 'iframe', 'frame', 'source', 'embed', 'input', 'audio', 'video', 'track'], 'url');
reflect('alt', 'alt', ['img', 'area', 'input']);
reflect('name', 'name', ['a', 'form', 'input', 'button', 'select', 'textarea', 'meta', 'img', 'iframe', 'param', 'map', 'object']);
reflect('value', 'value', ['input', 'option', 'button', 'li', 'param', 'select']);
reflect('type', 'type', ['input', 'button', 'script', 'link', 'style', 'a', 'ol', 'ul', 'embed', 'object', 'source']);
reflect('target', 'target', ['a', 'form', 'area', 'base']);
reflect('rel', 'rel', ['a', 'link', 'area']);
reflect('hreflang', 'hreflang', ['a', 'link']);
reflect('action', 'action', ['form'], 'url');
reflect('method', 'method', ['form']);
reflect('enctype', 'enctype', ['form']);
reflect('placeholder', 'placeholder', ['input', 'textarea']);
reflect('htmlFor', 'for', ['label']);
reflect('content', 'content', ['meta']);
reflect('charset', 'charset', ['meta', 'script']);
reflect('media', 'media', ['link', 'style']);
reflect('width', 'width', ['img', 'iframe', 'canvas', 'video', 'embed', 'table'], 'int');
reflect('height', 'height', ['img', 'iframe', 'canvas', 'video', 'embed'], 'int');
reflect('colSpan', 'colspan', ['td', 'th'], 'int'); reflect('rowSpan', 'rowspan', ['td', 'th'], 'int');
reflect('checked', 'checked', ['input'], 'bool'); reflect('disabled', 'disabled', null, 'bool');
reflect('selected', 'selected', ['option'], 'bool'); reflect('readOnly', 'readonly', ['input', 'textarea'], 'bool');
reflect('multiple', 'multiple', ['select', 'input'], 'bool'); reflect('hidden', 'hidden', null, 'bool');
reflect('async', 'async', ['script'], 'bool'); reflect('defer', 'defer', ['script'], 'bool');
accessor(P, 'text', function () { return this.nodeType === 1 && (this.tagName === 'A' || this.tagName === 'SCRIPT' || this.tagName === 'OPTION') ? textOf(this) : undefined; },
  function (v) { this.textContent = v; });
// Части URL у <a>/<area>
['protocol', 'host', 'hostname', 'port', 'pathname', 'search', 'hash', 'origin'].forEach(function (part) {
  accessor(P, part, function () {
    if (this.nodeType !== 1 || (this.tagName !== 'A' && this.tagName !== 'AREA')) return undefined;
    try { return new URL(this.href)[part]; } catch (e) { return part === 'protocol' ? ':' : ''; }
  }, function (v) {
    if (this.nodeType !== 1) return;
    try { var u = new URL(this.href); u[part] = v; this.setAttribute('href', u.protocol + '//' + u.host + u.pathname + u.search + u.hash); } catch (e) {}
  });
});
accessor(P, 'complete', function () { return this.tagName === 'IMG' ? true : undefined; });
accessor(P, 'naturalWidth', function () { return this.tagName === 'IMG' ? 0 : undefined; });
accessor(P, 'naturalHeight', function () { return this.tagName === 'IMG' ? 0 : undefined; });
accessor(P, 'form', function () { var n = this.parentNode; while (n && n.nodeType === 1) { if (n.tagName === 'FORM') return n; n = n.parentNode; } return null; });
accessor(P, 'elements', function () {
  return this.tagName === 'FORM' ? listOf(collect(this, function (e) { return ['input', 'select', 'textarea', 'button', 'fieldset'].indexOf(e.tagName.toLowerCase()) >= 0; }, [])) : undefined;
});
method(P, 'submit', function () {});
method(P, 'reset', function () {});

// ------------------------------------------------------------------ //
// style (CSSStyleDeclaration через Proxy поверх атрибута style) / classList / dataset
// ------------------------------------------------------------------ //
function kebab(s) { return s.replace(/[A-Z]/g, function (c) { return '-' + c.toLowerCase(); }); }
function camel(s) { return s.replace(/-([a-z])/g, function (_, c) { return c.toUpperCase(); }); }
function parseDecls(css) {
  var out = [];
  (css || '').split(';').forEach(function (d) {
    var i = d.indexOf(':'); if (i < 0) return;
    var k = d.slice(0, i).trim().toLowerCase(), v = d.slice(i + 1).trim(); if (k) out.push([k, v]);
  });
  return out;
}
function styleOf(el) {
  function read() { return parseDecls(el.getAttribute('style')); }
  function write(list) {
    var s = list.map(function (p) { return p[0] + ': ' + p[1]; }).join('; ');
    if (s) el.setAttribute('style', s + ';'); else el.removeAttribute('style');
  }
  function get(k) { k = kebab(k); var l = read(); for (var i = l.length - 1; i >= 0; i--) if (l[i][0] === k) return l[i][1]; return ''; }
  function set(k, v) {
    k = kebab(k); var l = read().filter(function (p) { return p[0] !== k; });
    v = v == null ? '' : String(v).trim(); if (v) l.push([k, v]); write(l);
  }
  var api = {
    getPropertyValue: function (k) { return get(k); }, setProperty: function (k, v) { set(k, v); },
    removeProperty: function (k) { var old = get(k); set(k, ''); return old; }, getPropertyPriority: function () { return ''; },
    item: function (i) { var l = read(); return l[i] ? l[i][0] : ''; }
  };
  return new Proxy(api, {
    get: function (t, k) {
      if (typeof k === 'symbol') return undefined;
      if (k === 'cssText') return el.getAttribute('style') || '';
      if (k === 'length') return read().length;
      if (k === 'cssFloat') return get('float');
      if (k in t) return t[k];
      return get(k);
    },
    set: function (t, k, v) {
      if (k === 'cssText') { if (v) el.setAttribute('style', String(v)); else el.removeAttribute('style'); }
      else set(k === 'cssFloat' ? 'float' : k, v);
      return true;
    },
    has: function (t, k) { return typeof k === 'string'; }
  });
}
accessor(P, 'style', function () { return this.nodeType === 1 ? styleOf(this) : undefined; },
  function (v) { if (this.nodeType === 1) { if (v) this.setAttribute('style', String(v)); else this.removeAttribute('style'); } });

accessor(P, 'classList', function () {
  var el = this;
  function read() { return (el.getAttribute('class') || '').split(/\s+/).filter(Boolean); }
  function write(a) { if (a.length) el.setAttribute('class', a.join(' ')); else if (el.hasAttribute('class')) el.setAttribute('class', ''); }
  var api = {
    contains: function (c) { return read().indexOf(String(c)) >= 0; },
    add: function () { var a = read(); for (var i = 0; i < arguments.length; i++) if (a.indexOf(String(arguments[i])) < 0) a.push(String(arguments[i])); write(a); },
    remove: function () { var a = read(); for (var i = 0; i < arguments.length; i++) { var j = a.indexOf(String(arguments[i])); if (j >= 0) a.splice(j, 1); } write(a); },
    toggle: function (c, force) {
      c = String(c); var has = read().indexOf(c) >= 0, want = force === undefined ? !has : !!force;
      if (want && !has) api.add(c); else if (!want && has) api.remove(c); return want;
    },
    replace: function (o, n) { var a = read(), i = a.indexOf(String(o)); if (i < 0) return false; a[i] = String(n); write(a); return true; },
    item: function (i) { return read()[i] || null; },
    toString: function () { return read().join(' '); },
    forEach: function (fn, t) { read().forEach(fn, t); }
  };
  Object.defineProperty(api, 'length', { get: function () { return read().length; } });
  Object.defineProperty(api, 'value', { get: function () { return el.getAttribute('class') || ''; }, set: function (v) { el.setAttribute('class', String(v)); } });
  return api;
}, function (v) { this.setAttribute('class', String(v)); });

accessor(P, 'dataset', function () {
  var el = this;
  return new Proxy({}, {
    get: function (t, k) { if (typeof k === 'symbol') return undefined; var v = el.getAttribute('data-' + kebab(k)); return v === null ? undefined : v; },
    set: function (t, k, v) { el.setAttribute('data-' + kebab(k), String(v)); return true; },
    deleteProperty: function (t, k) { el.removeAttribute('data-' + kebab(k)); return true; },
    has: function (t, k) { return el.hasAttribute('data-' + kebab(k)); },
    ownKeys: function () { return el.__attrNames().filter(function (n) { return n.indexOf('data-') === 0; }).map(function (n) { return camel(n.slice(5)); }); },
    getOwnPropertyDescriptor: function (t, k) { return el.hasAttribute('data-' + kebab(k)) ? { value: el.getAttribute('data-' + kebab(k)), enumerable: true, configurable: true, writable: true } : undefined; }
  });
});

// Геометрия: layout недоступен из JS (пока) — безопасные нули, чтобы код не падал
['offsetWidth', 'offsetHeight', 'offsetTop', 'offsetLeft', 'clientWidth', 'clientHeight', 'clientTop', 'clientLeft',
 'scrollWidth', 'scrollHeight', 'scrollTop', 'scrollLeft'].forEach(function (n) {
  accessor(P, n, function () { return this.nodeType === 1 ? 0 : undefined; }, function () {});
});
accessor(P, 'offsetParent', function () { return this.nodeType === 1 ? doc.body : undefined; });
method(P, 'getBoundingClientRect', function () { return { x: 0, y: 0, top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }; });
method(P, 'getClientRects', function () { return []; });
method(P, 'scrollIntoView', function () {});
method(P, 'scrollTo', function () {}); method(P, 'scroll', function () {});
method(P, 'focus', function () { if (this.nodeType === 1) { activeEl = this; fire(this, 'focus', false); } });
method(P, 'blur', function () { if (activeEl && same(activeEl, this)) { activeEl = null; fire(this, 'blur', false); } });
var activeEl = null;

// ------------------------------------------------------------------ //
// События на элементах: addEventListener / dispatchEvent со всплытием
// Ключ слушателей — node id (обёртка узла в JS не стабильна: живёт, пока на неё есть ссылки).
// ------------------------------------------------------------------ //
var LISTEN = Object.create(null);        // id -> { type -> [ {fn, capture, once} ] }
var HPROP = Object.create(null);         // id -> { type -> function }  (el.onclick = fn)
var ATTRFN = Object.create(null);        // код атрибута onxxx -> Function
var STOPPED = Symbol('stopped'), STOPIMM = Symbol('stopImm');
var EvP = global.Event && global.Event.prototype;
if (EvP) {
  method(EvP, 'stopPropagation', function () { Object.defineProperty(this, STOPPED, { value: true, configurable: true }); });
  method(EvP, 'stopImmediatePropagation', function () {
    Object.defineProperty(this, STOPPED, { value: true, configurable: true });
    Object.defineProperty(this, STOPIMM, { value: true, configurable: true });
  });
  method(EvP, 'composedPath', function () { return this.__path || []; });
  if (!('returnValue' in EvP)) accessor(EvP, 'returnValue', function () { return !this.defaultPrevented; }, function (v) { if (!v) this.preventDefault(); });
  if (!('srcElement' in EvP)) accessor(EvP, 'srcElement', function () { return this.target; });
  if (!('eventPhase' in EvP)) method(EvP, 'initEvent', function (t, b, c) { this.type = String(t); this.bubbles = !!b; this.cancelable = !!c; });
}
function bucket(n) { var id = idOf(n); return LISTEN[id] || (LISTEN[id] = Object.create(null)); }
method(P, 'addEventListener', function (type, fn, opts) {
  if (fn == null) return;
  type = String(type);
  var capture = typeof opts === 'boolean' ? opts : !!(opts && opts.capture), once = !!(opts && typeof opts === 'object' && opts.once);
  var b = bucket(this), arr = b[type] || (b[type] = []);
  for (var i = 0; i < arr.length; i++) if (arr[i].fn === fn && arr[i].capture === capture) return;
  arr.push({ fn: fn, capture: capture, once: once });
});
method(P, 'removeEventListener', function (type, fn, opts) {
  var b = LISTEN[idOf(this)]; if (!b || !b[type]) return;
  var capture = typeof opts === 'boolean' ? opts : !!(opts && opts.capture), arr = b[type];
  for (var i = 0; i < arr.length; i++) if (arr[i].fn === fn && arr[i].capture === capture) { arr.splice(i, 1); return; }
});
function handlerFor(n, type) {
  var props = HPROP[idOf(n)];
  if (props && props[type] !== undefined) return props[type];
  var code = n.getAttribute && n.getAttribute('on' + type);
  if (code) {
    var f = ATTRFN[code];
    if (!f) { try { f = ATTRFN[code] = new Function('event', code); } catch (e) { report(e); f = ATTRFN[code] = null; } }
    return f;
  }
  return null;
}
function invoke(n, ev, phase) {
  ev.currentTarget = n;
  var type = ev.type;
  if (phase !== 'capture') {
    var h = handlerFor(n, type);
    if (typeof h === 'function') {
      try { if (h.call(n, ev) === false) ev.preventDefault(); } catch (e) { report(e); }
    }
  }
  var b = LISTEN[idOf(n)], arr = b && b[type];
  if (!arr) return;
  var copy = arr.slice();
  for (var i = 0; i < copy.length; i++) {
    var l = copy[i];
    if (phase === 'capture' && !l.capture) continue;
    if (phase === 'bubble' && l.capture) continue;
    if (l.once) { var at = arr.indexOf(l); if (at >= 0) arr.splice(at, 1); }
    try { if (typeof l.fn === 'function') l.fn.call(n, ev); else l.fn.handleEvent(ev); } catch (e) { report(e); }
    if (ev[STOPIMM]) break;
  }
}
function eventPath(target) {
  var path = [], n = target;
  while (n) { path.push(n); n = n.parentNode; }
  return path;
}
function dispatchOn(target, ev) {
  if (!ev || typeof ev.type !== 'string') throw new TypeError("Failed to execute 'dispatchEvent': parameter 1 is not of type 'Event'.");
  var path = eventPath(target);
  try { Object.defineProperty(ev, '__path', { value: path.concat([doc, global]), configurable: true, writable: true }); } catch (e) {}
  ev.target = target;
  var i;
  for (i = path.length - 1; i > 0 && !ev[STOPPED]; i--) invoke(path[i], ev, 'capture');
  if (!ev[STOPPED]) invoke(target, ev, 'capture');
  if (!ev[STOPPED]) invoke(target, ev, 'bubble');
  if (ev.bubbles) {
    for (i = 1; i < path.length && !ev[STOPPED]; i++) invoke(path[i], ev, 'bubble');
    // document и window: их addEventListener (webapi) доставляет с исходным target
    if (!ev[STOPPED] && typeof doc.dispatchEvent === 'function' && ORIGIN) {
      ev[ORIGIN] = target; doc.dispatchEvent(ev);
      if (!ev[STOPPED] && typeof global.dispatchEvent === 'function') { ev[ORIGIN] = target; global.dispatchEvent(ev); }
      delete ev[ORIGIN];
    }
  }
  ev.currentTarget = null;
  return !ev.defaultPrevented;
}
method(P, 'dispatchEvent', function (ev) { return dispatchOn(this, ev); });
function fire(el, type, bubbles, extra) {
  var ev = new global.Event(type, { bubbles: bubbles, cancelable: true });
  if (extra) Object.keys(extra).forEach(function (k) { ev[k] = extra[k]; });
  return dispatchOn(el, ev);
}
method(P, 'click', function () {
  if (this.nodeType !== 1 || this.hasAttribute('disabled')) return;
  fire(this, 'click', true, { button: 0, detail: 1, clientX: 0, clientY: 0 });
});
// on<событие> как свойства
['click', 'dblclick', 'mousedown', 'mouseup', 'mouseover', 'mouseout', 'mousemove', 'mouseenter', 'mouseleave', 'contextmenu',
 'keydown', 'keyup', 'keypress', 'change', 'input', 'submit', 'reset', 'focus', 'blur', 'load', 'error', 'scroll', 'select',
 'touchstart', 'touchend', 'touchmove', 'wheel', 'resize', 'abort', 'dragstart', 'drop', 'copy', 'paste'].forEach(function (type) {
  accessor(P, 'on' + type, function () {
    var h = (HPROP[idOf(this)] || {})[type];
    return h === undefined ? null : h;
  }, function (fn) {
    if (this.nodeType !== 1) return;
    var id = idOf(this), props = HPROP[id] || (HPROP[id] = Object.create(null));
    if (typeof fn === 'function') props[type] = fn; else delete props[type];
  });
});
// Вызывается из GUI при клике мышью по странице: пробрасывает click в DOM, возвращает false, если preventDefault
Object.defineProperty(global, '__chimeraClick', { configurable: true, value: function (nodeId, x, y, button) {
  var target = null;
  (function find(n) {
    if (target) return;
    if (n.nodeType === 1 && idOf(n) === nodeId) { target = n; return; }
    var c = n.firstChild; while (c && !target) { find(c); c = c.nextSibling; }
  })(doc.__root());
  if (!target) return true;
  return fire(target, 'click', true, { button: button | 0, detail: 1, clientX: x | 0, clientY: y | 0 });
} });

// ------------------------------------------------------------------ //
// Document
// ------------------------------------------------------------------ //
function docDefine(name, get, set) { Object.defineProperty(doc, name, { get: get, set: set, configurable: true, enumerable: true }); }
docDefine('documentElement', function () { return doc.__root(); });
docDefine('nodeType', function () { return 9; });
docDefine('nodeName', function () { return '#document'; });
docDefine('doctype', function () { return null; });
function childTag(parent, tag) { var c = parent && parent.firstChild; while (c) { if (c.nodeType === 1 && c.tagName.toLowerCase() === tag) return c; c = c.nextSibling; } return null; }
docDefine('head', function () { return childTag(doc.__root(), 'head'); });
docDefine('body', function () { return childTag(doc.__root(), 'body'); }, function (v) {
  var old = childTag(doc.__root(), 'body'); if (old && v) doc.__root().replaceChild(v, old);
});
docDefine('title', function () {
  var t = doc.getElementsByTagName('title')[0];
  return t ? textOf(t).replace(/\s+/g, ' ').trim() : '';
}, function (v) {
  var t = doc.getElementsByTagName('title')[0];
  if (!t) { t = doc.createElement('title'); var h = doc.head || doc.__root(); h.appendChild(t); }
  t.textContent = String(v);
});
docDefine('URL', function () { return String(global.location && global.location.href || 'about:blank'); });
docDefine('documentURI', function () { return doc.URL; });
docDefine('domain', function () { return global.location ? String(global.location.hostname || '') : ''; });
docDefine('referrer', function () { return ''; });
docDefine('characterSet', function () { return 'UTF-8'; });
docDefine('charset', function () { return 'UTF-8'; });
docDefine('inputEncoding', function () { return 'UTF-8'; });
docDefine('compatMode', function () { return 'CSS1Compat'; });
docDefine('contentType', function () { return 'text/html'; });
docDefine('lastModified', function () { return new Date().toString(); });
docDefine('defaultView', function () { return global; });
docDefine('activeElement', function () { return activeEl || doc.body; });
docDefine('hidden', function () { return false; });
docDefine('visibilityState', function () { return 'visible'; });
docDefine('ownerDocument', function () { return null; });
docDefine('parentNode', function () { return null; });
docDefine('childNodes', function () { var r = doc.__root(); return r ? [r] : []; });
docDefine('firstChild', function () { return doc.__root(); });
docDefine('lastChild', function () { return doc.__root(); });
docDefine('nodeValue', function () { return null; });
docDefine('textContent', function () { return null; });
docDefine('implementation', function () {
  return { hasFeature: function () { return true; }, createHTMLDocument: function () { return doc; }, createDocument: function () { return doc; } };
});
var cookieJar = Object.create(null);
docDefine('cookie', function () {
  return Object.keys(cookieJar).map(function (k) { return k + '=' + cookieJar[k]; }).join('; ');
}, function (v) {
  var parts = String(v).split(';'), kv = parts[0], i = kv.indexOf('=');
  var k = (i < 0 ? '' : kv.slice(0, i)).trim(), val = i < 0 ? kv.trim() : kv.slice(i + 1).trim();
  var expired = parts.some(function (p) {
    p = p.trim().toLowerCase();
    if (p.indexOf('max-age=') === 0) return parseInt(p.slice(8), 10) <= 0;
    if (p.indexOf('expires=') === 0) { var d = Date.parse(p.slice(8)); return !isNaN(d) && d < Date.now(); }
    return false;
  });
  if (expired) delete cookieJar[k]; else cookieJar[k] = val;
});
function rootList(pred) { var r = doc.__root(), out = []; if (r && pred(r)) out.push(r); if (r) collect(r, pred, out); return out; }
doc.getElementsByTagName = function (n) { return listOf(rootList(tagPred(n))); };
doc.getElementsByTagNameNS = function (ns, n) { return listOf(rootList(tagPred(n))); };
doc.getElementsByClassName = function (c) { return listOf(rootList(classPred(c))); };
doc.getElementsByName = function (n) { n = String(n); return listOf(rootList(function (e) { return e.getAttribute('name') === n; })); };
doc.querySelector = function (s) {
  var r = doc.__root(); if (!r) return null;
  return r.__matches(String(s)) ? r : r.__qs(String(s));
};
doc.querySelectorAll = function (s) {
  var r = doc.__root(); if (!r) return listOf([]);
  var out = r.__qsa(String(s)); if (r.__matches(String(s))) out.unshift(r);
  return listOf(out);
};
docDefine('forms', function () { return listOf(rootList(function (e) { return e.tagName === 'FORM'; })); });
docDefine('images', function () { return listOf(rootList(function (e) { return e.tagName === 'IMG'; })); });
docDefine('links', function () { return listOf(rootList(function (e) { return (e.tagName === 'A' || e.tagName === 'AREA') && e.hasAttribute('href'); })); });
docDefine('anchors', function () { return listOf(rootList(function (e) { return e.tagName === 'A' && e.hasAttribute('name'); })); });
docDefine('applets', function () { return listOf([]); });
docDefine('embeds', function () { return listOf(rootList(function (e) { return e.tagName === 'EMBED'; })); });
docDefine('scripts', function () { return listOf(rootList(function (e) { return e.tagName === 'SCRIPT'; })); });
docDefine('styleSheets', function () { return []; });
docDefine('all', function () { return listOf(rootList(function () { return true; })); });
doc.createEvent = function (kind) {
  var ev = new global.Event('', {});
  ev.initCustomEvent = function (t, b, c, d) { ev.type = String(t); ev.bubbles = !!b; ev.cancelable = !!c; ev.detail = d; };
  ev.initMouseEvent = ev.initUIEvent = ev.initKeyboardEvent = function (t, b, c) { ev.type = String(t); ev.bubbles = !!b; ev.cancelable = !!c; };
  return ev;
};
doc.createCDATASection = function (d) { return doc.createTextNode(d); };
doc.createProcessingInstruction = function () { return doc.createComment(''); };
doc.createRange = function () {
  return { setStart: function () {}, setEnd: function () {}, selectNodeContents: function () {}, collapse: function () {},
    createContextualFragment: function (html) { var h = doc.createElement('div'); h.__setInner(String(html), false); var f = doc.createDocumentFragment(); while (h.firstChild) f.appendChild(h.firstChild); return f; },
    getBoundingClientRect: function () { return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }; } };
};
doc.getSelection = global.getSelection = function () { return { rangeCount: 0, toString: function () { return ''; }, removeAllRanges: function () {}, addRange: function () {} }; };
doc.hasFocus = function () { return true; };
doc.elementFromPoint = function () { return doc.body; };
doc.importNode = function (n, deep) { return n.cloneNode(!!deep); };
doc.adoptNode = function (n) { return n; };
// document.open/write/writeln/close: после загрузки страницы (а у нас скрипты исполняются после разбора)
// write дописывает разметку в конец <body>, как это делает браузер для уже загруженного документа
// после document.open(); open() очищает body.
var docOpened = false;
doc.open = function () { var b = doc.body; if (b) removeAll(b); docOpened = true; return doc; };
doc.write = function () {
  var html = Array.prototype.join.call(arguments, ''), b = doc.body || doc.__root();
  if (b) b.__setInner(html, true);
};
doc.writeln = function () { doc.write(Array.prototype.join.call(arguments, '') + '\n'); };
doc.close = function () { docOpened = false; };

// ------------------------------------------------------------------ //
// Window: остальное, что ожидает код страниц
// ------------------------------------------------------------------ //
function defGlobal(name, value) { if (!(name in global)) Object.defineProperty(global, name, { value: value, writable: true, configurable: true }); }
defGlobal('Image', function Image(w, h) { var i = doc.createElement('img'); if (w !== undefined) i.setAttribute('width', String(w)); if (h !== undefined) i.setAttribute('height', String(h)); return i; });
defGlobal('Option', function Option(text, value) { var o = doc.createElement('option'); if (text !== undefined) o.textContent = text; if (value !== undefined) o.setAttribute('value', String(value)); return o; });
function Storage() {
  var data = Object.create(null);
  return new Proxy({}, {
    get: function (t, k) {
      if (k === 'getItem') return function (x) { x = String(x); return x in data ? data[x] : null; };
      if (k === 'setItem') return function (x, v) { data[String(x)] = String(v); };
      if (k === 'removeItem') return function (x) { delete data[String(x)]; };
      if (k === 'clear') return function () { data = Object.create(null); };
      if (k === 'key') return function (i) { return Object.keys(data)[i] || null; };
      if (k === 'length') return Object.keys(data).length;
      if (typeof k === 'symbol') return undefined;
      return k in data ? data[k] : undefined;
    },
    set: function (t, k, v) { data[String(k)] = String(v); return true; },
    deleteProperty: function (t, k) { delete data[k]; return true; },
    has: function (t, k) { return k in data; },
    ownKeys: function () { return Object.keys(data); },
    getOwnPropertyDescriptor: function (t, k) { return k in data ? { value: data[k], enumerable: true, configurable: true, writable: true } : undefined; }
  });
}
defGlobal('localStorage', Storage());
defGlobal('sessionStorage', Storage());
defGlobal('history', { length: 1, state: null, scrollRestoration: 'auto', back: function () {}, forward: function () {}, go: function () {},
  pushState: function (s, t, url) { this.state = s; }, replaceState: function (s, t, url) { this.state = s; } });
defGlobal('getComputedStyle', function (el) {
  var decl = el && el.nodeType === 1 ? el.style : null;
  return new Proxy({}, {
    get: function (t, k) {
      if (typeof k === 'symbol') return undefined;
      if (k === 'getPropertyValue') return function (p) { return decl ? decl.getPropertyValue(p) : ''; };
      if (k === 'length') return 0;
      return decl ? decl[k] : '';
    }
  });
});
['MutationObserver', 'IntersectionObserver', 'ResizeObserver', 'PerformanceObserver'].forEach(function (name) {
  defGlobal(name, function (cb) {
    this.observe = function () {}; this.unobserve = function () {}; this.disconnect = function () {}; this.takeRecords = function () { return []; };
  });
});
defGlobal('CSS', { supports: function () { return false; }, escape: function (s) { return String(s).replace(/[^a-zA-Z0-9_\-]/g, function (c) { return '\\' + c; }); } });
defGlobal('DOMParser', function DOMParser() {
  this.parseFromString = function (html) {
    var root = doc.createElement('html'), body = doc.createElement('body'); root.appendChild(body);
    body.__setInner(String(html), false);
    return { documentElement: root, body: body, head: null, nodeType: 9, querySelector: function (s) { return root.querySelector(s); },
      querySelectorAll: function (s) { return root.querySelectorAll(s); }, getElementsByTagName: function (n) { return root.getElementsByTagName(n); },
      getElementById: function (id) { var r = null; collect(root, function (e) { if (e.getAttribute('id') === id) r = r || e; return false; }, []); return r; } };
  };
});
defGlobal('XMLSerializer', function XMLSerializer() { this.serializeToString = function (n) { return n.nodeType === 1 ? n.outerHTML : ser(n); }; });
if (typeof global.postMessage !== 'function') {
  global.postMessage = function (data) {
    setTimeout(function () { var ev = new global.Event('message'); ev.data = data; ev.origin = ''; ev.source = global; global.dispatchEvent(ev); }, 0);
  };
}
})(globalThis);
"""
