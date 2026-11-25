"""js/webapi.py — «браузерные» глобалы поверх голого QuickJS-NG: console,
window/self/top, location, navigator, таймеры (setTimeout/setInterval/
requestAnimationFrame), EventTarget/Event, atob/btoa, performance.now,
alert/confirm/prompt-заглушки и т.д.

АРХИТЕКТУРА (почему именно так):
  * Реализация — JS-прелюдия (PRELUDE ниже), выполняемая один раз на Engine,
    + тонкая Python-обёртка WebGlobals. Нативных колбэков в Cython НЕТ —
    js/engine.pyx не меняется (не нужна пересборка .pyd на Windows).
  * console не вызывает Python из JS: сообщения копятся в JS-буфере, а
    Python забирает их пачкой (flush_console) после каждого eval и тика.
    Порядок сообщений сохраняется; цена — вывод появляется после возврата
    из скрипта, а не посреди него (бесконечный цикл в JS ничего не напечатает).
  * Таймеры живут в JS (Map), а ДВИЖЕТ их Python: pump_timers() из
    QTimer-тика TabWidget (см. JS_EVENT_LOOP_TICK_MS — гранулярность
    таймеров = тик, ~16 мс). После КАЖДОГО колбэка таймера вызывается
    engine.pump_jobs() — микрозадачи идут между колбэками, как в браузере.
  * Навигация (location.href = ..., assign/replace/reload) только ЗАПИСЫВАЕТ
    запрос; Python забирает его через take_navigation() и сам решает, что
    делать (TabWidget эмитит navigate_requested).

ОГРАНИЧЕНИЯ v0.0.1: нет fetch/XMLHttpRequest/URL/localStorage;
addEventListener есть у window и document, но НЕ у отдельных элементов (их
методы ставит js/dom.pyx нативно и обработчиков там пока нет); часы —
Date.now() (стенные), не монотонные; load-событие стреляет сразу после
скриптов, не дожидаясь подресурсов.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import json
import logging
import sys
import time
from typing import Callable
from urllib.parse import urljoin

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chimera/0.0.1 Safari/537.36"
)

# handler(level, text, timestamp_seconds); level: log/info/debug/warn/error/clear
ConsoleHandler = Callable[[str, str, float], None]

PRELUDE = r"""
(function (global) {
'use strict';
if (global.__chimera) return;

const MAX_BUFFER = 5000;
const MAX_DEPTH = 2;
const state = {
  buf: [], dropped: 0, indent: '',
  counts: new Map(), labels: new Map(),
  timers: new Map(), seq: 0, nav: null,
  origin: Date.now(), href: 'about:blank',
};

function define(target, name, value) {
  Object.defineProperty(target, name,
    { value: value, writable: true, configurable: true, enumerable: false });
}

// ------------------------------------------------------------------ //
// inspect / форматирование аргументов console
// ------------------------------------------------------------------ //
const IDENT = /^[A-Za-z_$][A-Za-z0-9_$]*$/;

function quoteStr(s) {
  const q = (s.indexOf("'") >= 0 && s.indexOf('"') < 0) ? '"' : "'";
  let r = s.replace(/\\/g, '\\\\').replace(/\n/g, '\\n')
           .replace(/\r/g, '\\r').replace(/\t/g, '\\t');
  if (q === "'") r = r.replace(/'/g, "\\'");
  return q + r + q;
}

function errorText(e) {
  const s = e && e.stack;
  if (typeof s === 'string' && s) {
    const m = String(e.message);
    return (!m || s.indexOf(m) >= 0) ? s : String(e) + '\n' + s;
  }
  return String(e);
}

function ctorName(o) {
  try {
    const p = Object.getPrototypeOf(o);
    if (p === null) return '[Object: null prototype]';
    const c = p.constructor;
    return (c && c.name) || '';
  } catch (e) { return ''; }
}

function wrap(prefix, parts, open, close, level) {
  if (parts.length === 0) return prefix + open + close;
  const one = prefix + open + ' ' + parts.join(', ') + ' ' + close;
  if (one.length <= 72 && one.indexOf('\n') < 0) return one;
  const pad = '  '.repeat(level + 1);
  return prefix + open + '\n' + pad + parts.join(',\n' + pad) + '\n' +
         '  '.repeat(level) + close;
}

function nodeText(v) {
  switch (v.nodeType) {
    case 1: {
      let s = '<' + String(v.tagName || 'element').toLowerCase();
      try {
        const id = v.getAttribute && v.getAttribute('id');
        const cl = v.getAttribute && v.getAttribute('class');
        if (id) s += ' id="' + id + '"';
        if (cl) s += ' class="' + cl + '"';
      } catch (e) { /* игнорируем */ }
      return s + '>';
    }
    case 3: return '#text';
    case 8: return '#comment';
    case 9: return '#document';
    default: return '[object Node]';
  }
}

function inspect(v, level, seen) {
  switch (typeof v) {
    case 'string': return quoteStr(v);
    case 'number': return Object.is(v, -0) ? '-0' : String(v);
    case 'bigint': return String(v) + 'n';
    case 'symbol': return v.toString();
    case 'undefined': return 'undefined';
    case 'boolean': return String(v);
    case 'function': {
      let isClass = false;
      try { isClass = /^class[\s{]/.test(Function.prototype.toString.call(v)); } catch (e) { /* host */ }
      const n = v.name;
      return isClass ? '[class ' + (n || '(anonymous)') + ']'
                     : '[Function' + (n ? ': ' + n : ' (anonymous)') + ']';
    }
  }
  if (v === null) return 'null';
  if (seen.indexOf(v) >= 0) return '[Circular]';
  try {
    if (v instanceof Error) return level === 0 ? errorText(v) : '[' + String(v) + ']';
    if (v instanceof Date) return isNaN(v.getTime()) ? 'Invalid Date' : v.toISOString();
    if (v instanceof RegExp) return String(v);
    if (typeof v.nodeType === 'number' || typeof v.getElementById === 'function') {
      return typeof v.nodeType === 'number' ? nodeText(v) : '#document';
    }
    if (v instanceof Promise) return 'Promise {}';
    const name = ctorName(v);
    if (level > MAX_DEPTH) {
      return Array.isArray(v) ? '[Array]' : '[' + (name || 'Object') + ']';
    }
    seen.push(v);
    try {
      if (v instanceof Map) {
        const parts = [];
        for (const kv of v) parts.push(inspect(kv[0], level + 1, seen) + ' => ' + inspect(kv[1], level + 1, seen));
        return wrap('Map(' + v.size + ') ', parts, '{', '}', level);
      }
      if (v instanceof Set) {
        const parts = [];
        for (const x of v) parts.push(inspect(x, level + 1, seen));
        return wrap('Set(' + v.size + ') ', parts, '{', '}', level);
      }
      const isTyped = ArrayBuffer.isView(v) && !(v instanceof DataView);
      if (Array.isArray(v) || isTyped) {
        const parts = [];
        const n = Math.min(v.length, 100);
        for (let i = 0; i < n; i++) {
          parts.push(i in v ? inspect(v[i], level + 1, seen) : '<empty>');
        }
        if (v.length > n) parts.push('... ' + (v.length - n) + ' more items');
        return wrap(isTyped ? name + '(' + v.length + ') ' : '', parts, '[', ']', level);
      }
      const keys = Object.keys(v);
      const syms = Object.getOwnPropertySymbols(v).filter(function (s) {
        return Object.prototype.propertyIsEnumerable.call(v, s);
      });
      const all = keys.concat(syms);
      const parts = [];
      const n = Math.min(all.length, 100);
      for (let i = 0; i < n; i++) {
        const k = all[i];
        const d = Object.getOwnPropertyDescriptor(v, k);
        let val;
        if (d && (d.get || d.set)) val = d.get ? (d.set ? '[Getter/Setter]' : '[Getter]') : '[Setter]';
        else val = inspect(d ? d.value : v[k], level + 1, seen);
        const ks = typeof k === 'symbol' ? '[' + k.toString() + ']' : (IDENT.test(k) ? k : quoteStr(k));
        parts.push(ks + ': ' + val);
      }
      if (all.length > n) parts.push('... ' + (all.length - n) + ' more properties');
      const prefix = (name && name !== 'Object') ? name + ' ' : '';
      return wrap(prefix, parts, '{', '}', level);
    } finally { seen.pop(); }
  } catch (e) {
    try { return String(v); } catch (e2) { return '[object]'; }
  }
}

function formatArgs(args) {
  if (args.length === 0) return '';
  const first = args[0];
  let out = '';
  let i = 1;
  if (typeof first === 'string' && args.length > 1 && first.indexOf('%') >= 0) {
    out = first.replace(/%([sdifjoOc%])/g, function (m, f) {
      if (f === '%') return '%';
      if (i >= args.length) return m;
      const a = args[i++];
      switch (f) {
        case 's': return typeof a === 'string' ? a
                 : (typeof a === 'object' && a !== null) ? inspect(a, 1, []) : inspect(a, 0, []).replace(/^'|'$/g, '');
        case 'd': return (typeof a === 'object' && a !== null) || typeof a === 'symbol' ? 'NaN'
                 : (typeof a === 'bigint' ? a + 'n' : String(Number(a)));
        case 'i': return (typeof a === 'object' && a !== null) || typeof a === 'symbol' ? 'NaN'
                 : (typeof a === 'bigint' ? a + 'n' : String(parseInt(a, 10)));
        case 'f': return typeof a === 'symbol' ? 'NaN' : String(parseFloat(a));
        case 'j': try { return JSON.stringify(a); } catch (e) { return '[Circular]'; }
        case 'o': case 'O': return inspect(a, 0, []);
        case 'c': return '';
      }
      return m;
    });
  } else {
    out = typeof first === 'string' ? first : inspect(first, 0, []);
  }
  for (; i < args.length; i++) {
    const a = args[i];
    out += ' ' + (typeof a === 'string' ? a : inspect(a, 0, []));
  }
  return out;
}

// ------------------------------------------------------------------ //
// console
// ------------------------------------------------------------------ //
function emit(level, text) {
  if (state.indent) {
    text = text.split('\n').map(function (l) { return state.indent + l; }).join('\n');
  }
  if (state.buf.length >= MAX_BUFFER) { state.buf.shift(); state.dropped++; }
  state.buf.push([level, text, Date.now()]);
}
function report(e) {
  const text = errorText(e).split('\n').filter(function (l) {
    return l.indexOf('<chimera:webapi>') < 0 && l.indexOf('apply (native)') < 0;
  }).join('\n').replace(/\s+$/, '');
  emit('error', 'Uncaught ' + text);
}
function logger(level) { return function () { emit(level, formatArgs(Array.prototype.slice.call(arguments))); }; }

function table(data, cols) {
  if (data === null || typeof data !== 'object') { emit('log', formatArgs([data])); return; }
  const entries = data instanceof Map ? Array.from(data.entries())
    : data instanceof Set ? Array.from(data).map(function (x, i) { return [i, x]; })
    : Object.keys(data).map(function (k) { return [k, data[k]]; });
  const rows = [], keys = [];
  let hasValues = false;
  entries.forEach(function (e) {
    const r = { '(index)': String(e[0]) }, row = e[1];
    if (row !== null && typeof row === 'object') {
      Object.keys(row).forEach(function (k) {
        if (cols && cols.indexOf(k) < 0) return;
        if (keys.indexOf(k) < 0) keys.push(k);
        r[k] = inspect(row[k], 1, []);
      });
    } else { hasValues = true; r['Values'] = inspect(row, 1, []); }
    rows.push(r);
  });
  const head = ['(index)'].concat(keys, hasValues ? ['Values'] : []);
  const cell = function (r, h) { return r[h] === undefined ? '' : r[h]; };
  const width = head.map(function (h) {
    return Math.max.apply(null, [h.length].concat(rows.map(function (r) { return cell(r, h).length; })));
  });
  const line = function (cells) {
    return '\u2502 ' + cells.map(function (c, i) { return c.padEnd(width[i]); }).join(' \u2502 ') + ' \u2502';
  };
  const sep = function (l, m, r) {
    return l + width.map(function (w) { return '\u2500'.repeat(w + 2); }).join(m) + r;
  };
  emit('log', [sep('\u250c', '\u252c', '\u2510'), line(head), sep('\u251c', '\u253c', '\u2524')]
    .concat(rows.map(function (r) { return line(head.map(function (h) { return cell(r, h); })); }),
            [sep('\u2514', '\u2534', '\u2518')]).join('\n'));
}

const consoleObj = {
  log: logger('log'), info: logger('info'), debug: logger('debug'),
  warn: logger('warn'), error: logger('error'),
  trace: function () {
    const st = String(new Error().stack || '').split('\n').slice(1).join('\n');
    const msg = formatArgs(Array.prototype.slice.call(arguments));
    emit('log', 'Trace' + (msg ? ': ' + msg : '') + (st ? '\n' + st : ''));
  },
  assert: function (cond) {
    if (cond) return;
    const msg = formatArgs(Array.prototype.slice.call(arguments, 1));
    emit('error', 'Assertion failed' + (msg ? ': ' + msg : ''));
  },
  dir: function (obj) { emit('log', inspect(obj, 0, [])); },
  dirxml: logger('log'),
  table: table,
  group: function () {
    if (arguments.length) emit('log', formatArgs(Array.prototype.slice.call(arguments)));
    state.indent += '  ';
  },
  groupEnd: function () { state.indent = state.indent.slice(2); },
  count: function (label) {
    label = label === undefined ? 'default' : String(label);
    const n = (state.counts.get(label) || 0) + 1;
    state.counts.set(label, n);
    emit('log', label + ': ' + n);
  },
  countReset: function (label) { state.counts.delete(label === undefined ? 'default' : String(label)); },
  time: function (label) { state.labels.set(label === undefined ? 'default' : String(label), Date.now()); },
  timeLog: function (label) {
    label = label === undefined ? 'default' : String(label);
    if (!state.labels.has(label)) { emit('warn', "Timer '" + label + "' does not exist"); return; }
    const extra = formatArgs(Array.prototype.slice.call(arguments, 1));
    emit('log', label + ': ' + (Date.now() - state.labels.get(label)) + 'ms' + (extra ? ' ' + extra : ''));
  },
  timeEnd: function (label) {
    label = label === undefined ? 'default' : String(label);
    consoleObj.timeLog(label);
    state.labels.delete(label);
  },
  clear: function () { state.indent = ''; emit('clear', ''); },
};
consoleObj.groupCollapsed = consoleObj.group;
define(global, 'console', consoleObj);

// ------------------------------------------------------------------ //
// DOMException, Event, CustomEvent, EventTarget
// ------------------------------------------------------------------ //
if (typeof global.DOMException !== 'function') {
  class DOMException extends Error {
    constructor(message, name) { super(message === undefined ? '' : String(message)); this.name = name === undefined ? 'Error' : String(name); }
  }
  define(global, 'DOMException', DOMException);
}

const LISTENERS = Symbol('listeners');
const STOP = Symbol('stop');
// ORIGIN: исходная цель события при всплытии элемент -> document -> window (ставит js/dom_shim.py,
// который забирает символ из временного глобала __chimeraEvents и удаляет его).
const ORIGIN = Symbol('origin');

class Event {
  constructor(type, init) {
    init = init || {};
    this.type = String(type);
    this.bubbles = !!init.bubbles;
    this.cancelable = !!init.cancelable;
    this.defaultPrevented = false;
    this.target = null;
    this.currentTarget = null;
    this.isTrusted = false;
    this.timeStamp = Date.now() - state.origin;
  }
  preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
  stopPropagation() { /* дерева распространения нет */ }
  stopImmediatePropagation() { define(this, STOP, true); }
}
class CustomEvent extends Event {
  constructor(type, init) { super(type, init); this.detail = init && init.detail !== undefined ? init.detail : null; }
}

function listenersOf(t) {
  let m = t[LISTENERS];
  if (!m) { m = new Map(); define(t, LISTENERS, m); }
  return m;
}
function addListener(type, fn, opts) {
  if (fn === null || fn === undefined) return;
  type = String(type);
  const once = typeof opts === 'object' && opts !== null && !!opts.once;
  const capture = typeof opts === 'boolean' ? opts : !!(opts && opts.capture);
  const m = listenersOf(this);
  let arr = m.get(type);
  if (!arr) { arr = []; m.set(type, arr); }
  for (let i = 0; i < arr.length; i++) if (arr[i].fn === fn && arr[i].capture === capture) return;
  arr.push({ fn: fn, once: once, capture: capture });
}
function removeListener(type, fn, opts) {
  const arr = this[LISTENERS] && this[LISTENERS].get(String(type));
  if (!arr) return;
  const capture = typeof opts === 'boolean' ? opts : !!(opts && opts.capture);
  for (let i = 0; i < arr.length; i++) {
    if (arr[i].fn === fn && arr[i].capture === capture) { arr.splice(i, 1); return; }
  }
}
function dispatch(ev) {
  if (!(ev instanceof Event)) throw new TypeError("Failed to execute 'dispatchEvent': parameter 1 is not of type 'Event'.");
  return deliver.call(this, ev, ev[ORIGIN] || this);
}
// target — исходная цель события (для всплытия document -> window он остаётся document).
function deliver(ev, target) {
  ev.target = target;
  ev.currentTarget = this;
  const arr = this[LISTENERS] && this[LISTENERS].get(ev.type);
  if (arr) {
    const copy = arr.slice();
    for (let i = 0; i < copy.length; i++) {
      const l = copy[i];
      if (l.once) { const at = arr.indexOf(l); if (at >= 0) arr.splice(at, 1); }
      try {
        if (typeof l.fn === 'function') l.fn.call(this, ev); else l.fn.handleEvent(ev);
      } catch (e) { report(e); }
      if (ev[STOP]) break;
    }
  }
  const h = this['on' + ev.type];
  if (typeof h === 'function') { try { h.call(this, ev); } catch (e) { report(e); } }
  ev.currentTarget = null;
  return !ev.defaultPrevented;
}
function mixinEventTarget(t) {
  define(t, 'addEventListener', addListener);
  define(t, 'removeEventListener', removeListener);
  define(t, 'dispatchEvent', dispatch);
}
class EventTarget {}
define(EventTarget.prototype, 'addEventListener', addListener);
define(EventTarget.prototype, 'removeEventListener', removeListener);
define(EventTarget.prototype, 'dispatchEvent', dispatch);
define(global, 'Event', Event);
define(global, 'CustomEvent', CustomEvent);
define(global, 'EventTarget', EventTarget);
try { Object.defineProperty(global, '__chimeraEvents', { value: { ORIGIN: ORIGIN }, configurable: true }); } catch (e) {}

// ------------------------------------------------------------------ //
// Таймеры (движет Python: __chimera.step)
// ------------------------------------------------------------------ //
function addTimer(fn, delay, args, repeat) {
  if (typeof fn === 'string') { const src = fn; fn = function () { return (0, eval)(src); }; }
  else if (typeof fn !== 'function') throw new TypeError('The callback provided as parameter 1 is not a function.');
  delay = Number(delay);
  if (!(delay >= 0) || delay > 2147483647) delay = 0;
  if (repeat && delay < 1) delay = 1;
  const id = ++state.seq;
  state.timers.set(id, { id: id, fn: fn, args: args, repeat: repeat, delay: delay, due: Date.now() + delay });
  return id;
}
function clearTimer(id) { state.timers.delete(Number(id)); }
define(global, 'setTimeout', function setTimeout(fn, delay) {
  return addTimer(fn, delay, Array.prototype.slice.call(arguments, 2), false);
});
define(global, 'setInterval', function setInterval(fn, delay) {
  return addTimer(fn, delay, Array.prototype.slice.call(arguments, 2), true);
});
define(global, 'clearTimeout', function clearTimeout(id) { clearTimer(id); });
define(global, 'clearInterval', function clearInterval(id) { clearTimer(id); });
define(global, 'requestAnimationFrame', function requestAnimationFrame(cb) {
  if (typeof cb !== 'function') throw new TypeError('The callback provided as parameter 1 is not a function.');
  return addTimer(function () { cb(global.performance.now()); }, 16, [], false);
});
define(global, 'cancelAnimationFrame', function cancelAnimationFrame(id) { clearTimer(id); });
if (typeof global.queueMicrotask !== 'function') {
  define(global, 'queueMicrotask', function queueMicrotask(fn) {
    if (typeof fn !== 'function') throw new TypeError('The callback provided as parameter 1 is not a function.');
    Promise.resolve().then(fn).catch(report);
  });
}

// ------------------------------------------------------------------ //
// performance, atob/btoa, alert/confirm/prompt, matchMedia
// ------------------------------------------------------------------ //
define(global, 'performance', {
  now: function () { return Date.now() - state.origin; },
  get timeOrigin() { return state.origin; },
  mark: function () {}, measure: function () {},
});

const B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
define(global, 'btoa', function btoa(input) {
  const s = String(input);
  let out = '';
  for (let i = 0; i < s.length; i += 3) {
    const a = s.charCodeAt(i), b = s.charCodeAt(i + 1), c = s.charCodeAt(i + 2);
    if (a > 255 || b > 255 || c > 255) {
      throw new global.DOMException('The string to be encoded contains characters outside of the Latin1 range.', 'InvalidCharacterError');
    }
    const n = (a << 16) | ((b || 0) << 8) | (c || 0);
    out += B64[(n >> 18) & 63] + B64[(n >> 12) & 63] +
           (i + 1 < s.length ? B64[(n >> 6) & 63] : '=') +
           (i + 2 < s.length ? B64[n & 63] : '=');
  }
  return out;
});
define(global, 'atob', function atob(input) {
  let s = String(input).replace(/[\t\n\f\r ]+/g, '');
  if (s.length % 4 === 0) s = s.replace(/==?$/, '');
  if (s.length % 4 === 1 || /[^A-Za-z0-9+\/]/.test(s)) {
    throw new global.DOMException('The string to be decoded is not correctly encoded.', 'InvalidCharacterError');
  }
  let out = '', buf = 0, bits = 0;
  for (let i = 0; i < s.length; i++) {
    buf = (buf << 6) | B64.indexOf(s[i]);
    bits += 6;
    if (bits >= 8) {
      bits -= 8;
      out += String.fromCharCode((buf >> bits) & 255);
      buf &= (1 << bits) - 1;
    }
  }
  return out;
});

define(global, 'alert', function alert(msg) { emit('warn', '[alert] ' + (arguments.length ? String(msg) : '')); });
define(global, 'confirm', function confirm(msg) { emit('warn', '[confirm] ' + String(msg) + ' -> false'); return false; });
define(global, 'prompt', function prompt(msg) { emit('warn', '[prompt] ' + String(msg) + ' -> null'); return null; });
define(global, 'matchMedia', function matchMedia(q) {
  return { matches: false, media: String(q), onchange: null,
    addListener: function () {}, removeListener: function () {},
    addEventListener: function () {}, removeEventListener: function () {},
    dispatchEvent: function () { return true; } };
});
['scrollTo', 'scroll', 'scrollBy', 'focus', 'blur'].forEach(function (n) {
  define(global, n, function () {});
});

// ------------------------------------------------------------------ //
// window, location, navigator, screen
// ------------------------------------------------------------------ //
['window', 'self', 'top', 'parent', 'frames'].forEach(function (n) { define(global, n, global); });

const URL_RE = /^([A-Za-z][A-Za-z0-9+.\-]*:)(?:\/\/(?:[^\/?#@]*@)?([^\/?#:]*)(?::(\d*))?)?([^?#]*)(\?[^#]*)?(#.*)?$/;
const location = {};
function navigate(url, kind) { state.nav = { url: String(url), kind: kind }; }
function setLocation(href) {
  state.href = String(href);
  const m = URL_RE.exec(state.href);
  const hasHost = !!m && state.href.substr(m[1].length, 2) === '//';
  const protocol = m ? m[1] : '';
  const hostname = (m && m[2]) || '';
  const port = (m && m[3]) || '';
  define(location, 'protocol', protocol);
  define(location, 'hostname', hostname);
  define(location, 'port', port);
  define(location, 'host', hostname + (port ? ':' + port : ''));
  define(location, 'pathname', (m && m[4]) || (hasHost ? '/' : ''));
  define(location, 'search', m && m[5] && m[5] !== '?' ? m[5] : '');
  define(location, 'hash', m && m[6] && m[6] !== '#' ? m[6] : '');
  define(location, 'origin', (protocol === 'http:' || protocol === 'https:') ? protocol + '//' + location.host
                            : protocol === 'file:' ? 'file://' : 'null');
}
Object.defineProperty(location, 'href', {
  get: function () { return state.href; },
  set: function (v) { navigate(v, 'assign'); },
  enumerable: true, configurable: true,
});
define(location, 'assign', function assign(u) { navigate(u, 'assign'); });
define(location, 'replace', function replace(u) { navigate(u, 'replace'); });
define(location, 'reload', function reload() { navigate(state.href, 'reload'); });
define(location, 'toString', function toString() { return state.href; });
setLocation('about:blank');

function locationAccessor(target) {
  Object.defineProperty(target, 'location', {
    get: function () { return location; },
    set: function (v) { navigate(v, 'assign'); },
    enumerable: true, configurable: true,
  });
}
locationAccessor(global);

const screenObj = { width: 1024, height: 768, availWidth: 1024, availHeight: 768, colorDepth: 24, pixelDepth: 24 };
define(global, 'screen', screenObj);
define(global, 'devicePixelRatio', 1);
['scrollX', 'scrollY', 'pageXOffset', 'pageYOffset'].forEach(function (n) { define(global, n, 0); });
mixinEventTarget(global);

function setViewport(w, h) {
  define(global, 'innerWidth', w);
  define(global, 'innerHeight', h);
  define(global, 'outerWidth', w);
  define(global, 'outerHeight', h);
  screenObj.width = screenObj.availWidth = Math.max(screenObj.width, w);
  screenObj.height = screenObj.availHeight = Math.max(screenObj.height, h);
}
setViewport(1024, 768);

function theDocument() {
  return (typeof global.document === 'object' && global.document !== null) ? global.document : null;
}
function setReadyState(s) {
  const d = theDocument();
  if (!d) return;
  try { define(d, 'readyState', s); } catch (e) { /* host-объект не принял — не критично */ }
}

// document.currentScript: минимальный объект-«слепок» выполняемого скрипта (настоящего
// DOM-узла у нас здесь нет — Python знает только атрибуты). null вне выполнения скрипта.
function setCurrentScript(info) {
  const d = theDocument();
  if (!d) return;
  let value = null;
  if (info) {
    const attrs = { src: info.src || null, type: info.type || null,
                    async: info.async ? '' : null, defer: info.defer ? '' : null,
                    nomodule: info.nomodule ? '' : null };
    value = {
      nodeType: 1, nodeName: 'SCRIPT', tagName: 'SCRIPT',
      src: info.src || '', type: info.type || '', async: !!info.async, defer: !!info.defer,
      noModule: !!info.nomodule, text: info.text || '',
      getAttribute: function (n) { const v = attrs[String(n).toLowerCase()]; return v === undefined ? null : v; },
      hasAttribute: function (n) { return this.getAttribute(n) !== null; },
      ownerDocument: d,
    };
  }
  try { define(d, 'currentScript', value); } catch (e) { /* host-объект не принял — не критично */ }
}

// ------------------------------------------------------------------ //
// Интерфейс для Python (WebGlobals)
// ------------------------------------------------------------------ //
define(global, '__chimera', {
  init: function (cfg) {
    const ua = String(cfg.userAgent);
    define(global, 'navigator', {
      userAgent: ua, appName: 'Netscape', appCodeName: 'Mozilla',
      appVersion: ua.replace(/^Mozilla\//, ''), platform: String(cfg.platform),
      language: String(cfg.language), languages: [String(cfg.language)],
      onLine: true, cookieEnabled: false, webdriver: false, vendor: '',
      hardwareConcurrency: 4, maxTouchPoints: 0,
    });
    const d = theDocument();
    if (d) { mixinEventTarget(d); locationAccessor(d); setReadyState('loading'); setCurrentScript(null); }
  },
  reset: function () {
    state.timers.clear(); state.counts.clear(); state.labels.clear();
    state.indent = ''; state.nav = null;
    delete global[LISTENERS];
    const d = theDocument();
    if (d) { delete d[LISTENERS]; setReadyState('loading'); setCurrentScript(null); }
    global.onload = null;
  },
  setLocation: setLocation,
  setViewport: setViewport,
  setCurrentScript: setCurrentScript,
  step: function (now) {
    let best = null, code = 0;
    state.timers.forEach(function (t) {
      if (t.due <= now && (best === null || t.due < best.due || (t.due === best.due && t.id < best.id))) best = t;
    });
    if (best !== null) {
      code = 1;
      if (best.repeat) best.due = now + best.delay; else state.timers.delete(best.id);
      try { best.fn.apply(global, best.args); } catch (e) { report(e); }
    }
    if (state.buf.length) code |= 2;
    return code;
  },
  drain: function () {
    const out = state.buf;
    state.buf = [];
    if (state.dropped) {
      out.unshift(['warn', '(' + state.dropped + ' console messages dropped)', Date.now()]);
      state.dropped = 0;
    }
    return JSON.stringify(out);
  },
  fire: function (name) {
    const d = theDocument();
    if (name === 'DOMContentLoaded') {
      setReadyState('interactive');
      const ev = new Event(name, { bubbles: true });
      if (d) deliver.call(d, ev, d);
      deliver.call(global, ev, d || global);
    } else {
      if (name === 'load') setReadyState('complete');
      dispatch.call(global, new Event(name));
    }
  },
  takeNav: function () {
    const n = state.nav;
    state.nav = null;
    return n === null ? null : JSON.stringify(n);
  },
  pendingTimers: function () { return state.timers.size; },
});
})(globalThis);
"""


class WebGlobals:
    """Python-сторона веб-глобалов для ОДНОГО Engine (один на вкладку).

    Порядок использования в TabWidget:
        web = WebGlobals(engine, on_console=...)
        dom.bind_to_engine(document, engine)     # document должен уже быть
        web.install()                            # ... чтобы получить addEventListener
        # на каждой загрузке страницы:
        web.begin_page(url, viewport)            # сброс таймеров/слушателей, location
        engine.eval(script); web.flush_console() # после каждого скрипта
        web.fire_load_events()
        # в QTimer-тике:
        web.pump()                               # микрозадачи + таймеры + консоль
    """

    def __init__(
        self,
        engine,
        *,
        on_console: ConsoleHandler | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
        language: str = "en-US",
        max_timers_per_pump: int = 50,
        storage=None,
    ):
        self._engine = engine
        self._on_console = on_console or self._stderr_handler
        self._user_agent = user_agent
        self._language = language
        self._max_timers = max_timers_per_pump
        self._page_url = "about:blank"
        self._installed = False
        # storage.bridge.TabStorage этой вкладки или None: тогда localStorage/sessionStorage —
        # in-memory заглушки из js/dom_shim.py, а indexedDB отсутствует.
        self._storage = storage

    # -- установка ---------------------------------------------------- #

    def install(self, page_url: str = "about:blank", viewport: tuple[int, int] = (1024, 768)) -> None:
        if self._installed:
            return
        self._engine.eval(PRELUDE, filename="<chimera:webapi>")
        if self._storage is not None:
            # localStorage/sessionStorage/indexedDB: ДО dom_shim, который свои заглушки
            # определяет только если эти глобалы ещё не заняты
            from js.storage_shim import STORAGE_SHIM_JS
            self._engine.eval(STORAGE_SHIM_JS, filename="<chimera:storage>")
        # DOM Level 0/1 для элементов (innerHTML, style, className, события со всплытием, ...)
        from js.dom_shim import SHIM_JS
        self._engine.eval(SHIM_JS, filename="<chimera:dom>")
        cfg = {
            "userAgent": self._user_agent,
            "platform": self._platform(),
            "language": self._language,
        }
        self._engine.eval(f"__chimera.init({json.dumps(cfg)})", filename="<chimera:webapi>")
        self._installed = True
        self.begin_page(page_url, viewport)

    def begin_page(self, page_url: str, viewport: tuple[int, int] | None = None) -> None:
        """Новая страница в том же Engine: сбрасывает таймеры, слушатели
        window/document и счётчики консоли, обновляет location/viewport.
        Глобальные переменные прошлой страницы это НЕ очищает (см. TabWidget)."""
        self._page_url = page_url
        self._call("__chimera.reset()")
        self._call(f"__chimera.setLocation({json.dumps(page_url)})")
        if self._storage is not None:
            snapshot = self._storage.attach(page_url)
            self._call(f"__chimeraStorage.init({json.dumps(snapshot)})")
        if viewport is not None:
            self._call(f"__chimera.setViewport({int(viewport[0])}, {int(viewport[1])})")

    # -- консоль ------------------------------------------------------ #

    def flush_console(self) -> int:
        """Забирает накопленные console-сообщения и отдаёт их handler'у;
        возвращает число сообщений."""
        if not self._installed:
            return 0
        self._pump_storage()   # записи в хранилища, сделанные скриптом, не должны ждать следующего тика
        raw = self._engine.eval("__chimera.drain()", filename="<chimera:webapi>")
        entries = json.loads(raw) if raw else []
        for level, text, timestamp_ms in entries:
            self._on_console(level, text, timestamp_ms / 1000.0)
        return len(entries)

    def report(self, level: str, text: str) -> None:
        """Сообщение со стороны Python (не из JS) в ту же консоль, что и console.*."""
        self._on_console(level, text, time.time())

    def report_error(self, text: str) -> None:
        """Ошибка со стороны Python (напр. JSEvalError скрипта) — как console.error."""
        self.report("error", text)

    # -- таймеры ------------------------------------------------------ #

    def pump(self) -> None:
        """Один тик event loop (вызывается из QTimer вкладки): микрозадачи
        -> созревшие таймеры (не более max_timers_per_pump) -> вывод консоли.
        Микрозадачи прокачиваются СНАЧАЛА (как checkpoint после скрипта) и
        затем после КАЖДОГО колбэка таймера, как в браузере — иначе
        Promise.then из одного setTimeout выполнился бы позже следующего."""
        if not self._installed:
            return
        self._engine.pump_jobs()
        now = time.time() * 1000.0
        step = f"__chimera.step({now!r})"
        code = int(self._engine.eval(step, filename="<chimera:webapi>"))
        budget = self._max_timers
        while code & 1 and budget > 0:
            self._engine.pump_jobs()
            budget -= 1
            code = int(self._engine.eval(step, filename="<chimera:webapi>"))
        self._pump_storage()
        if code & 2:
            self.flush_console()

    # -- хранилища ---------------------------------------------------- #

    _STORAGE_ROUNDS = 32   # раундов «исполнить операции -> доставить ответы» за один вызов

    def _pump_storage(self) -> None:
        """Исполняет очередь операций JS (localStorage/IndexedDB) и доставляет ответы. Колбэки ответов
        могут породить новые операции — повторяем раунды (до _STORAGE_ROUNDS), чтобы цепочка зависимых
        IndexedDB-запросов проходила за один тик, а не по 16 мс на звено."""
        storage = self._storage
        if storage is None or not self._installed:
            return
        for _ in range(self._STORAGE_ROUNDS):
            raw = self._engine.eval("__chimeraStorage.take()", filename="<chimera:storage>")
            incoming = storage.take_inbox()
            if not raw and not incoming:
                break
            out = storage.process(json.loads(raw)) if raw else []
            out += incoming
            if not out:
                continue
            try:
                self._engine.eval(f"__chimeraStorage.deliver({json.dumps(out)})", filename="<chimera:storage>")
            except Exception as exc:  # noqa: BLE001 — сбой одного обработчика не должен ронять тик
                self.report_error(f"storage: {exc}")
            self._engine.pump_jobs()

    def finalize_storage(self) -> None:
        """Страница выгружается (навигация/закрытие вкладки): дописываем в sqlite то, что скрипт
        положил в очередь после последнего тика. Ответы не доставляем — получателя уже нет."""
        storage = self._storage
        if storage is None or not self._installed:
            return
        try:
            raw = self._engine.eval("__chimeraStorage.take()", filename="<chimera:storage>")
            if raw:
                storage.process(json.loads(raw))
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("chimera").warning("не удалось сохранить хвост очереди хранилища: %s", exc)

    def pending_timers(self) -> int:
        return int(self._call("__chimera.pendingTimers()") or 0) if self._installed else 0

    def set_viewport(self, width: int, height: int) -> None:
        """window.innerWidth/innerHeight/outerWidth/outerHeight (при resize вкладки)."""
        if self._installed:
            self._call(f"__chimera.setViewport({int(width)}, {int(height)})")

    def fire_event(self, name: str) -> None:
        """Событие на window (напр. 'resize'); ошибки обработчиков идут в консоль."""
        if self._installed:
            self._call(f"__chimera.fire({json.dumps(name)})")
            self.flush_console()

    def set_current_script(self, info: dict | None) -> None:
        """document.currentScript на время выполнения скрипта (None — сбросить).
        info: src/type/async/defer/nomodule/text (см. setCurrentScript в прелюдии)."""
        if self._installed:
            self._call(f"__chimera.setCurrentScript({json.dumps(info)})")

    # -- события страницы / навигация --------------------------------- #

    def fire_load_events(self) -> None:
        """DOMContentLoaded (document -> window), затем load (window)."""
        self._call('__chimera.fire("DOMContentLoaded")')
        self._call('__chimera.fire("load")')
        self.flush_console()

    def take_navigation(self) -> tuple[str, str] | None:
        """Запрос навигации из JS (location.href=, assign/replace/reload) ->
        (абсолютный url, kind) или None. Якорные ('#x') и javascript: URL
        игнорируются — перезагрузки страницы они не вызывают."""
        if not self._installed:
            return None
        raw = self._engine.eval("__chimera.takeNav()", filename="<chimera:webapi>")
        if not raw:
            return None
        request = json.loads(raw)
        url = str(request["url"]).strip()
        if not url or url.startswith("#") or url.lower().startswith("javascript:"):
            return None
        return urljoin(self._page_url, url), request["kind"]

    # -- внутреннее --------------------------------------------------- #

    def _call(self, code: str):
        return self._engine.eval(code, filename="<chimera:webapi>")

    @staticmethod
    def _platform() -> str:
        if sys.platform.startswith("win"):
            return "Win32"
        if sys.platform == "darwin":
            return "MacIntel"
        return "Linux x86_64"

    @staticmethod
    def _stderr_handler(level: str, text: str, _timestamp: float) -> None:
        if level != "clear":
            print(f"[console.{level}] {text}", file=sys.stderr)
