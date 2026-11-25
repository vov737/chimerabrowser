"""
JS-слой хранилищ: localStorage, sessionStorage, IndexedDB (+ IDBKeyRange, StorageEvent и др.).

Выполняется один раз на Engine из WebGlobals.install(), ПОСЛЕ js/webapi.PRELUDE (нужны
EventTarget/Event/DOMException) и ДО js/dom_shim (тот определяет in-memory localStorage
только если его ещё нет). Сторона Python — storage/bridge.py, протокол — в его docstring.

  __chimeraStorage.init(snapshot)  — начальное состояние страницы (вызывается на каждой загрузке)
  __chimeraStorage.take()          — JSON очереди исходящих операций ("" если пусто)
  __chimeraStorage.deliver(list)   — ответы на операции и события других вкладок

Значения IndexedDB: структурное клонирование «lite». Date, Map, Set, RegExp, ArrayBuffer,
TypedArray, Error, BigInt, undefined, NaN/±Infinity кодируются в помеченный JSON и
возвращаются обратно; циклические ссылки, функции, Blob/File -> DataCloneError.
Транзакции авто-коммитятся, когда не осталось запросов (микрозадача после колбэка).
Не реализовано: блокировка upgrade открытыми соединениями (`blocked`), durability hints.
"""
# Vibecoded with Claude Sonnet 5.5 on High effort

STORAGE_SHIM_JS = r"""
(function (global) {
"use strict";
var Q = [];                       // исходящие операции
var pending = new Map();          // id операции -> колбэк ответа
var nextOp = 1, nextTx = 1;
var ORIGIN = global.__chimeraEvents && global.__chimeraEvents.ORIGIN;   // dom_shim удалит global.__chimeraEvents позже
var state = { persistent: false, quota: 8 * 1024 * 1024, ready: false };

function send(op, cb) { op.id = nextOp++; pending.set(op.id, cb); Q.push(op); return op.id; }
function post(op) { Q.push(op); }
function dexc(name, msg) { return new DOMException(msg === undefined ? name : msg, name); }
function report(e) { try { console.error('Uncaught ' + (e && e.stack ? e.stack : e)); } catch (_) {} }
function hidden(o, name, value) { Object.defineProperty(o, name, { value: value, writable: true, configurable: true, enumerable: false }); }
function utf8len(s) {
  var n = 0;
  for (var i = 0; i < s.length; i++) {
    var c = s.charCodeAt(i);
    if (c < 0x80) n += 1; else if (c < 0x800) n += 2;
    else if (c >= 0xd800 && c < 0xdc00 && i + 1 < s.length) { n += 4; i++; } else n += 3;
  }
  return n;
}

// ================================================================== //
// StorageEvent
// ================================================================== //
class StorageEvent extends Event {
  constructor(type, init) {
    super(type, init);
    init = init || {};
    this.key = init.key === undefined ? null : init.key;
    this.oldValue = init.oldValue === undefined ? null : init.oldValue;
    this.newValue = init.newValue === undefined ? null : init.newValue;
    this.url = init.url === undefined ? '' : String(init.url);
    this.storageArea = init.storageArea === undefined ? null : init.storageArea;
  }
}
hidden(global, 'StorageEvent', StorageEvent);

// ================================================================== //
// Web Storage (снимок + очередь записей)
// ================================================================== //
var METHODS = ['getItem', 'setItem', 'removeItem', 'clear', 'key'];
function Storage() { throw new TypeError('Illegal constructor'); }
hidden(global, 'Storage', Storage);
function makeStorage(kind) {
  var data = new Map();
  var size = 0;
  function entrySize(k, v) { return utf8len(k) + utf8len(v); }
  var api = {
    getItem: function (k) { k = String(k); return data.has(k) ? data.get(k) : null; },
    setItem: function (k, v) {
      k = String(k); v = String(v);
      var old = data.has(k) ? data.get(k) : null;
      if (old === v) return;
      var projected = size - (old === null ? 0 : entrySize(k, old)) + entrySize(k, v);
      if (projected > state.quota) throw dexc('QuotaExceededError', "Failed to execute 'setItem' on 'Storage': Setting the value of '" + k + "' exceeded the quota.");
      data.set(k, v); size = projected;
      if (state.persistent) post({ t: kind, a: 'set', k: k, v: v });
    },
    removeItem: function (k) {
      k = String(k);
      if (!data.has(k)) return;
      size -= entrySize(k, data.get(k)); data.delete(k);
      if (state.persistent) post({ t: kind, a: 'remove', k: k });
    },
    clear: function () {
      if (data.size === 0) return;
      data.clear(); size = 0;
      if (state.persistent) post({ t: kind, a: 'clear' });
    },
    key: function (i) { i = Number(i); var keys = Array.from(data.keys()).sort(); return i >= 0 && i < keys.length ? keys[i] : null; },
  };
  var proxy = new Proxy(Object.create(Storage.prototype), {     // прототип Storage -> localStorage instanceof Storage
    get: function (t, k) {
      if (typeof k === 'symbol') return k === Symbol.toStringTag ? 'Storage' : undefined;
      if (k === 'length') return data.size;
      if (METHODS.indexOf(k) >= 0) return api[k];
      if (k === 'constructor') return Storage;
      return data.has(k) ? data.get(k) : undefined;
    },
    set: function (t, k, v) { if (typeof k !== 'symbol') api.setItem(k, v); return true; },
    deleteProperty: function (t, k) { if (typeof k !== 'symbol') api.removeItem(k); return true; },
    has: function (t, k) { return typeof k === 'string' && (k === 'length' || METHODS.indexOf(k) >= 0 || data.has(k)); },
    ownKeys: function () { return Array.from(data.keys()).sort(); },
    getOwnPropertyDescriptor: function (t, k) {
      return typeof k === 'string' && data.has(k) ? { value: data.get(k), enumerable: true, configurable: true, writable: true } : undefined;
    },
  });
  // Внутренний доступ для доставки событий/инициализации
  hidden(api, '_load', function (obj) {
    data.clear(); size = 0;
    Object.keys(obj || {}).forEach(function (k) { data.set(k, obj[k]); size += entrySize(k, obj[k]); });
  });
  hidden(api, '_apply', function (k, v, clear) {
    if (clear) { data.clear(); size = 0; return; }
    if (data.has(k)) size -= entrySize(k, data.get(k));
    if (v === null || v === undefined) data.delete(k); else { data.set(k, v); size += entrySize(k, v); }
  });
  return { proxy: proxy, api: api };
}
var LS = makeStorage('ls'), SS = makeStorage('ss');
hidden(global, 'localStorage', LS.proxy);
hidden(global, 'sessionStorage', SS.proxy);

// ================================================================== //
// Кодирование значений (structured clone lite) и ключей
// ================================================================== //
function b64(bytes) {
  var s = '', chunk = 0x2000;
  for (var i = 0; i < bytes.length; i += chunk) s += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  return btoa(s);
}
function unb64(str) {
  var bin = atob(str), out = new Uint8Array(bin.length);
  for (var i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}
var TA = ['Int8Array', 'Uint8Array', 'Uint8ClampedArray', 'Int16Array', 'Uint16Array', 'Int32Array', 'Uint32Array',
          'Float32Array', 'Float64Array', 'BigInt64Array', 'BigUint64Array'];
var RESERVED = ['$t', '$d', '$bin'];
function encodeValue(v, seen) {
  var t = typeof v;
  if (v === undefined) return { $t: 'u' };
  if (v === null || t === 'boolean' || t === 'string') return v;
  if (t === 'number') return isFinite(v) ? (Object.is(v, -0) ? { $t: 'n', v: '-0' } : v) : { $t: 'n', v: String(v) };
  if (t === 'bigint') return { $t: 'bi', v: v.toString() };
  if (t === 'function' || t === 'symbol') throw dexc('DataCloneError', 'value could not be cloned');
  if (seen.indexOf(v) >= 0) throw dexc('DataCloneError', 'cyclic structures are not supported');
  seen.push(v);
  var out;
  if (v instanceof Date) out = { $d: isNaN(v.getTime()) ? null : v.getTime() };
  else if (v instanceof RegExp) out = { $t: 're', s: v.source, f: v.flags };
  else if (v instanceof ArrayBuffer) out = { $t: 'ab', $bin: b64(new Uint8Array(v)) };
  else if (ArrayBuffer.isView(v)) {
    var ctor = v.constructor && v.constructor.name;
    out = { $t: 'ta', c: TA.indexOf(ctor) >= 0 ? ctor : 'DataView', $bin: b64(new Uint8Array(v.buffer, v.byteOffset, v.byteLength)) };
  }
  else if (v instanceof Map) { out = { $t: 'm', v: [] }; v.forEach(function (val, key) { out.v.push([encodeValue(key, seen), encodeValue(val, seen)]); }); }
  else if (v instanceof Set) { out = { $t: 's', v: [] }; v.forEach(function (val) { out.v.push(encodeValue(val, seen)); }); }
  else if (v instanceof Error) out = { $t: 'e', n: v.name, m: v.message };
  else if (Array.isArray(v)) { out = []; for (var i = 0; i < v.length; i++) out.push(encodeValue(v[i], seen)); }
  else {
    var keys = Object.keys(v), o = {}, wrap = false;
    for (var j = 0; j < keys.length; j++) {
      if (RESERVED.indexOf(keys[j]) >= 0) wrap = true;
      o[keys[j]] = encodeValue(v[keys[j]], seen);
    }
    out = wrap ? { $t: 'o', v: o } : o;
  }
  seen.pop();
  return out;
}
function decodeValue(v) {
  if (v === null || typeof v !== 'object') return v;
  if (Array.isArray(v)) return v.map(decodeValue);
  if ('$d' in v && Object.keys(v).length === 1) return new Date(v.$d === null ? NaN : v.$d);
  var tag = v.$t;
  if (tag === undefined) { var o = {}; Object.keys(v).forEach(function (k) { o[k] = decodeValue(v[k]); }); return o; }
  switch (tag) {
    case 'u': return undefined;
    case 'n': return v.v === '-0' ? -0 : Number(v.v);
    case 'bi': return BigInt(v.v);
    case 're': return new RegExp(v.s, v.f);
    case 'ab': return unb64(v.$bin).buffer;
    case 'ta': { var bytes = unb64(v.$bin); return v.c === 'DataView' ? new DataView(bytes.buffer) : new global[v.c](bytes.buffer); }
    case 'm': { var m = new Map(); v.v.forEach(function (p) { m.set(decodeValue(p[0]), decodeValue(p[1])); }); return m; }
    case 's': { var s = new Set(); v.v.forEach(function (x) { s.add(decodeValue(x)); }); return s; }
    case 'e': { var E = global[v.n] && global[v.n].prototype instanceof Error ? global[v.n] : Error; return new E(v.m); }
    case 'o': { var r = {}; Object.keys(v.v).forEach(function (k) { r[k] = decodeValue(v.v[k]); }); return r; }
  }
  return v;
}
function cloneValue(v) { return encodeValue(v, []); }

function encKey(k) {
  var t = typeof k;
  if (t === 'number') { if (isNaN(k)) throw dexc('DataError', 'The parameter is not a valid key.'); return k; }
  if (t === 'string') return k;
  if (k instanceof Date) { if (isNaN(k.getTime())) throw dexc('DataError', 'The parameter is not a valid key.'); return { $date: k.getTime() }; }
  if (k instanceof ArrayBuffer) return { $bin: b64(new Uint8Array(k)) };
  if (ArrayBuffer.isView(k)) return { $bin: b64(new Uint8Array(k.buffer, k.byteOffset, k.byteLength)) };
  if (Array.isArray(k)) return k.map(encKey);
  throw dexc('DataError', 'The parameter is not a valid key.');
}
function decKey(k) {
  if (Array.isArray(k)) return k.map(decKey);
  if (k !== null && typeof k === 'object') { if ('$date' in k) return new Date(k.$date); if ('$bin' in k) return unb64(k.$bin).buffer; }
  return k;
}
function typeRank(k) { return typeof k === 'number' ? 1 : k instanceof Date ? 2 : typeof k === 'string' ? 3 : Array.isArray(k) ? 5 : 4; }
function cmpKeys(a, b) {
  var ra = typeRank(a), rb = typeRank(b);
  if (ra !== rb) return ra < rb ? -1 : 1;
  if (ra === 1) return a < b ? -1 : a > b ? 1 : 0;
  if (ra === 2) { var x = a.getTime(), y = b.getTime(); return x < y ? -1 : x > y ? 1 : 0; }
  if (ra === 3) return a < b ? -1 : a > b ? 1 : 0;
  if (ra === 5) {
    for (var i = 0; i < Math.min(a.length, b.length); i++) { var c = cmpKeys(a[i], b[i]); if (c) return c; }
    return a.length < b.length ? -1 : a.length > b.length ? 1 : 0;
  }
  var ua = new Uint8Array(a instanceof ArrayBuffer ? a : a.buffer), ub = new Uint8Array(b instanceof ArrayBuffer ? b : b.buffer);
  for (var j = 0; j < Math.min(ua.length, ub.length); j++) if (ua[j] !== ub[j]) return ua[j] < ub[j] ? -1 : 1;
  return ua.length < ub.length ? -1 : ua.length > ub.length ? 1 : 0;
}

// ================================================================== //
// IDBKeyRange
// ================================================================== //
class IDBKeyRange {
  constructor(lower, upper, lowerOpen, upperOpen) {
    hidden(this, '_l', lower); hidden(this, '_u', upper); hidden(this, '_lo', !!lowerOpen); hidden(this, '_uo', !!upperOpen);
  }
  get lower() { return this._l; } get upper() { return this._u; }
  get lowerOpen() { return this._lo; } get upperOpen() { return this._uo; }
  includes(key) {
    key = decKey(encKey(key));
    if (this._l !== undefined) { var c = cmpKeys(key, this._l); if (c < 0 || (c === 0 && this._lo)) return false; }
    if (this._u !== undefined) { var d = cmpKeys(key, this._u); if (d > 0 || (d === 0 && this._uo)) return false; }
    return true;
  }
  static only(v) { encKey(v); return new IDBKeyRange(v, v, false, false); }
  static lowerBound(v, open) { encKey(v); return new IDBKeyRange(v, undefined, open, true); }
  static upperBound(v, open) { encKey(v); return new IDBKeyRange(undefined, v, true, open); }
  static bound(l, u, lo, uo) {
    encKey(l); encKey(u);
    var c = cmpKeys(l, u);
    if (c > 0 || (c === 0 && (lo || uo))) throw dexc('DataError', 'The lower key is greater than the upper key (or they are equal and one bound is open).');
    return new IDBKeyRange(l, u, lo, uo);
  }
}
function rangeArg(q) {   // ключ | IDBKeyRange | undefined -> описание диапазона для Python (или null)
  if (q === undefined || q === null) return null;
  if (q instanceof IDBKeyRange) {
    return { lower: q._l === undefined ? null : encKey(q._l), upper: q._u === undefined ? null : encKey(q._u), lowerOpen: q._lo, upperOpen: q._uo };
  }
  var k = encKey(q);
  return { lower: k, upper: k, lowerOpen: false, upperOpen: false };
}

// ================================================================== //
// Классы IndexedDB
// ================================================================== //
function listOf(names) {   // DOMStringList
  var a = names.slice();
  hidden(a, 'contains', function (n) { return names.indexOf(n) >= 0; });
  hidden(a, 'item', function (i) { return a[i] === undefined ? null : a[i]; });
  return a;
}
function stop(ev) { ev.stopPropagation = function () { hidden(ev, '_stopped', true); }; }
function fireOn(target, ev, origin) {
  // origin — исходная цель события (запрос) при всплытии request -> transaction -> database: без него
  // e.target на верхних уровнях был бы самим tx/db, а не запросом
  if (ORIGIN) ev[ORIGIN] = origin === undefined ? target : origin;
  try { target.dispatchEvent(ev); } catch (e) { report(e); }
}

class IDBRequest extends EventTarget {
  constructor(source, tx) {
    super();
    hidden(this, '_state', 'pending'); hidden(this, '_result', undefined); hidden(this, '_error', null);
    hidden(this, '_source', source === undefined ? null : source); hidden(this, '_tx', tx === undefined ? null : tx);
    this.onsuccess = null; this.onerror = null;
  }
  get readyState() { return this._state; }
  get result() { if (this._state !== 'done') throw dexc('InvalidStateError', 'The request has not finished.'); return this._result; }
  get error() { if (this._state !== 'done') throw dexc('InvalidStateError', 'The request has not finished.'); return this._error; }
  get source() { return this._source; }
  get transaction() { return this._tx; }
}
class IDBOpenDBRequest extends IDBRequest {
  constructor() { super(null, null); this.onblocked = null; this.onupgradeneeded = null; }
}
class IDBVersionChangeEvent extends Event {
  constructor(type, init) { super(type, init); init = init || {}; this.oldVersion = init.oldVersion || 0; this.newVersion = init.newVersion === undefined ? null : init.newVersion; }
}
hidden(global, 'IDBVersionChangeEvent', IDBVersionChangeEvent);

function succeed(req, result) {
  req._state = 'done'; req._result = result; req._error = null;
  var ev = new Event('success'); stop(ev); fireOn(req, ev);
}
// Ошибка запроса: событие error всплывает request -> transaction -> database; если не отменено
// (preventDefault) — транзакция abort'ится с этой ошибкой.
function failRequest(req, error) {
  req._state = 'done'; req._result = undefined; req._error = error;
  var ev = new Event('error', { bubbles: true, cancelable: true }); stop(ev);
  var tx = req._tx;
  fireOn(req, ev);
  if (tx && !ev._stopped) { fireOn(tx, ev, req); if (!ev._stopped) fireOn(tx.db, ev, req); }
  if (tx && !ev.defaultPrevented) tx._abort(error);
}

var conns = new Map();   // id соединения -> IDBDatabase (открытые в этой странице)

class IDBTransaction extends EventTarget {
  constructor(db, storeNames, mode) {
    super();
    hidden(this, '_id', nextTx++); hidden(this, '_db', db); hidden(this, '_names', storeNames); hidden(this, '_mode', mode);
    hidden(this, '_pending', 0); hidden(this, '_state', 'active'); hidden(this, '_error', null);
    hidden(this, '_stores', {}); hidden(this, '_requests', []); hidden(this, '_gen', 0); hidden(this, '_upgrade', null);
    hidden(this, '_schemaBackup', null);
    this.oncomplete = null; this.onerror = null; this.onabort = null;
    this._schedule();
  }
  get db() { return this._db; } get mode() { return this._mode; } get error() { return this._error; }
  get objectStoreNames() { return listOf(this._mode === 'versionchange' ? Object.keys(this._db._schema).sort() : this._names.slice().sort()); }
  get durability() { return 'default'; }
  objectStore(name) {
    name = String(name);
    if (this._state === 'finished' || this._state === 'aborted') throw dexc('InvalidStateError', 'The transaction has finished.');
    if (this._mode !== 'versionchange' && this._names.indexOf(name) < 0) throw dexc('NotFoundError', "The specified object store was not found in this transaction's scope.");
    if (!this._db._schema[name]) throw dexc('NotFoundError', 'The specified object store was not found.');
    return this._stores[name] || (this._stores[name] = new IDBObjectStore(this, name));
  }
  abort() {
    if (this._state === 'finished' || this._state === 'aborted') throw dexc('InvalidStateError', 'The transaction has already completed or aborted.');
    this._abort(null);
  }
  commit() { if (this._state !== 'active') throw dexc('InvalidStateError', 'The transaction is not active.'); this._tryCommit(); }
  _schedule() {
    // Проверка авто-коммита ПОСЛЕ всех уже поставленных в очередь продолжений пользовательского кода
    // (await/then): иначе проверка, поставленная раньше продолжения, видела бы pending == 0 и коммитила
    // транзакцию до того, как код успеет создать следующий запрос. Актуальна только последняя проверка.
    var self = this, gen = ++this._gen;
    Promise.resolve().then(function () { if (gen === self._gen) self._tryCommit(); });
  }
  _tryCommit() {
    if (this._state !== 'active' || this._pending > 0) return;     // коммит произойдёт, когда завершится последний запрос
    this._state = 'committing';
    var self = this;
    send({ t: 'idb', a: 'txEnd', tx: this._id, commit: true }, function () {
      self._state = 'finished';
      if (self._upgrade) { self._upgrade(); return; }
      var ev = new Event('complete'); stop(ev); fireOn(self, ev);
    });
  }
  _abort(error) {
    if (this._state === 'finished' || this._state === 'aborted') return;
    this._state = 'aborted'; this._error = error;
    post({ t: 'idb', a: 'txEnd', tx: this._id, commit: false });
    if (this._schemaBackup) this._db._schema = this._schemaBackup;     // откат JS-копии схемы (upgrade)
    this._requests.forEach(function (r) {
      if (r._state === 'pending') { r._state = 'done'; r._error = dexc('AbortError', 'The transaction was aborted.'); var ev = new Event('error', { bubbles: true }); stop(ev); fireOn(r, ev); }
    });
    var ev = new Event('abort', { bubbles: true }); stop(ev);
    fireOn(this, ev); if (!ev._stopped) fireOn(this._db, ev, this);
    if (this._upgrade) { this._db._upgradeAborted(); }
  }
  _request(source, op, decodeFn, request) {
    if (this._state !== 'active') throw dexc('TransactionInactiveError', 'The transaction is not active.');
    var tx = this, req = request || new IDBRequest(source, this);
    req._state = 'pending'; this._requests.push(req); this._pending++;
    op.t = 'idb'; op.a = 'req'; op.tx = this._id; op.db = this._db._name; op.rw = this._mode !== 'readonly';
    send(op, function (msg) {
      tx._pending--;
      if (tx._state === 'aborted') return;
      if (msg.err) failRequest(req, dexc(msg.err.name, msg.err.message));
      else { var res; try { res = decodeFn ? decodeFn(msg.r) : msg.r; } catch (e) { failRequest(req, e); return; } succeed(req, res); }
      tx._schedule();
    });
    return req;
  }
}

class IDBDatabase extends EventTarget {
  constructor(name, info) {
    super();
    hidden(this, '_name', name); hidden(this, '_version', info.version); hidden(this, '_conn', info.conn); hidden(this, '_closed', false);
    hidden(this, '_schema', {}); hidden(this, '_upgradeTx', null); hidden(this, '_openReq', null);
    var self = this;
    info.stores.forEach(function (s) {
      var idx = {};
      s.indexes.forEach(function (i) { idx[i.name] = { keyPath: i.keyPath, unique: i.unique, multiEntry: i.multiEntry }; });
      self._schema[s.name] = { keyPath: s.keyPath, autoIncrement: s.autoIncrement, indexes: idx };
    });
    this.onabort = null; this.onclose = null; this.onerror = null; this.onversionchange = null;
  }
  get name() { return this._name; } get version() { return this._version; }
  get objectStoreNames() { return listOf(Object.keys(this._schema).sort()); }
  close() { if (this._closed) return; this._closed = true; conns.delete(this._conn); post({ t: 'idb', a: 'closeConn', conn: this._conn }); }
  transaction(names, mode) {
    if (this._closed) throw dexc('InvalidStateError', 'The database connection is closing.');
    if (this._upgradeTx && this._upgradeTx._state === 'active') throw dexc('InvalidStateError', 'A versionchange transaction is running.');
    names = typeof names === 'string' ? [names] : Array.prototype.slice.call(names).map(String);
    if (names.length === 0) throw dexc('InvalidAccessError', 'The storeNames parameter is empty.');
    mode = mode === undefined ? 'readonly' : String(mode);
    if (mode !== 'readonly' && mode !== 'readwrite') throw new TypeError("The mode provided ('" + mode + "') is not one of 'readonly' or 'readwrite'.");
    for (var i = 0; i < names.length; i++) if (!this._schema[names[i]]) throw dexc('NotFoundError', "One of the specified object stores was not found.");
    return new IDBTransaction(this, names, mode);
  }
  createObjectStore(name, options) {
    var tx = this._upgradeTx;
    if (!tx || tx._state !== 'active') throw dexc('InvalidStateError', 'The database is not running a version change transaction.');
    name = String(name); options = options || {};
    if (this._schema[name]) throw dexc('ConstraintError', 'An object store with the specified name already exists.');
    var kp = options.keyPath === undefined ? null : options.keyPath;
    if (kp !== null && typeof kp !== 'string' && !Array.isArray(kp)) kp = String(kp);
    if (Array.isArray(kp)) kp = kp.map(String);
    if (options.autoIncrement && (kp === '' || Array.isArray(kp))) throw dexc('InvalidAccessError', 'autoIncrement cannot be used with an empty or array keyPath.');
    this._schema[name] = { keyPath: kp, autoIncrement: !!options.autoIncrement, indexes: {} };
    tx._pending++;
    send({ t: 'idb', a: 'schema', what: 'createStore', tx: tx._id, name: name, keyPath: kp, autoIncrement: !!options.autoIncrement },
      function (m) { tx._pending--; if (m.err) tx._abort(dexc(m.err.name, m.err.message)); else tx._schedule(); });
    return tx.objectStore(name);
  }
  deleteObjectStore(name) {
    var tx = this._upgradeTx;
    if (!tx || tx._state !== 'active') throw dexc('InvalidStateError', 'The database is not running a version change transaction.');
    name = String(name);
    if (!this._schema[name]) throw dexc('NotFoundError', 'The specified object store was not found.');
    delete this._schema[name]; delete tx._stores[name];
    tx._pending++;
    send({ t: 'idb', a: 'schema', what: 'deleteStore', tx: tx._id, name: name }, function (m) { tx._pending--; if (m.err) tx._abort(dexc(m.err.name, m.err.message)); else tx._schedule(); });
  }
  _upgradeAborted() {
    var r = this._openReq; this._closed = true; conns.delete(this._conn); post({ t: 'idb', a: 'closeConn', conn: this._conn });
    if (r) { r._state = 'done'; r._result = undefined; r._error = dexc('AbortError', 'The upgrade transaction was aborted.'); r._tx = null; var ev = new Event('error', { bubbles: true, cancelable: true }); stop(ev); fireOn(r, ev); }
  }
}

class IDBObjectStore {
  constructor(tx, name) { hidden(this, '_tx', tx); hidden(this, '_name', name); hidden(this, '_idx', {}); }
  get _def() { var d = this._tx._db._schema[this._name]; if (!d) throw dexc('InvalidStateError', 'The object store has been deleted.'); return d; }
  get name() { return this._name; } get transaction() { return this._tx; }
  get keyPath() { return this._def.keyPath; } get autoIncrement() { return this._def.autoIncrement; }
  get indexNames() { return listOf(Object.keys(this._def.indexes).sort()); }
  _write(method, value, key) {
    if (this._tx._mode === 'readonly') throw dexc('ReadOnlyError', 'The transaction is read-only.');
    var def = this._def, args = {};
    if (def.keyPath !== null && key !== undefined) throw dexc('DataError', 'The object store uses in-line keys and the key parameter was provided.');
    if (def.keyPath === null && !def.autoIncrement && key === undefined) throw dexc('DataError', 'The object store uses out-of-line keys and has no key generator and the key parameter was not provided.');
    args.value = cloneValue(value);
    args.key = key === undefined ? null : encKey(key);
    return this._tx._request(this, { store: this._name, m: method, args: args }, decKey);
  }
  add(value, key) { return this._write('add', value, key); }
  put(value, key) { return this._write('put', value, key); }
  get(q) { return query(this, null, 'get', q, null, function (r) { return r.found ? decodeValue(r.v) : undefined; }); }
  getKey(q) { return query(this, null, 'getKey', q, null, function (r) { return r.found ? decKey(r.v) : undefined; }); }
  getAll(q, count) { return query(this, null, 'getAll', q, count, function (r) { return r.map(decodeValue); }); }
  getAllKeys(q, count) { return query(this, null, 'getAllKeys', q, count, function (r) { return r.map(decKey); }); }
  count(q) { return query(this, null, 'count', q, null, null); }
  delete(q) {
    if (this._tx._mode === 'readonly') throw dexc('ReadOnlyError', 'The transaction is read-only.');
    if (q === undefined) throw dexc('DataError', 'The parameter is not a valid key.');
    return query(this, null, 'delete', q, null, function () { return undefined; });
  }
  clear() {
    if (this._tx._mode === 'readonly') throw dexc('ReadOnlyError', 'The transaction is read-only.');
    return this._tx._request(this, { store: this._name, m: 'clear', args: {} }, function () { return undefined; });
  }
  openCursor(q, dir) { return openCursor(this, null, q, dir, false); }
  openKeyCursor(q, dir) { return openCursor(this, null, q, dir, true); }
  index(name) {
    name = String(name);
    if (!this._def.indexes[name]) throw dexc('NotFoundError', 'The specified index was not found.');
    return this._idx[name] || (this._idx[name] = new IDBIndex(this, name));
  }
  createIndex(name, keyPath, options) {
    var tx = this._tx;
    if (tx._mode !== 'versionchange' || tx._state !== 'active') throw dexc('InvalidStateError', 'The database is not running a version change transaction.');
    name = String(name); options = options || {};
    var def = this._def;
    if (def.indexes[name]) throw dexc('ConstraintError', 'An index with the specified name already exists.');
    if (typeof keyPath !== 'string' && !Array.isArray(keyPath)) throw dexc('SyntaxError', 'The keyPath argument contains an invalid key path.');
    if (Array.isArray(keyPath) && options.multiEntry) throw dexc('InvalidAccessError', 'multiEntry is not allowed with an array keyPath.');
    def.indexes[name] = { keyPath: Array.isArray(keyPath) ? keyPath.map(String) : keyPath, unique: !!options.unique, multiEntry: !!options.multiEntry };
    tx._pending++;
    send({ t: 'idb', a: 'schema', what: 'createIndex', tx: tx._id, store: this._name, name: name, keyPath: def.indexes[name].keyPath, unique: !!options.unique, multiEntry: !!options.multiEntry },
      function (m) { tx._pending--; if (m.err) tx._abort(dexc(m.err.name, m.err.message)); else tx._schedule(); });
    return this.index(name);
  }
  deleteIndex(name) {
    var tx = this._tx;
    if (tx._mode !== 'versionchange' || tx._state !== 'active') throw dexc('InvalidStateError', 'The database is not running a version change transaction.');
    name = String(name);
    if (!this._def.indexes[name]) throw dexc('NotFoundError', 'The specified index was not found.');
    delete this._def.indexes[name]; delete this._idx[name];
    tx._pending++;
    send({ t: 'idb', a: 'schema', what: 'deleteIndex', tx: tx._id, store: this._name, name: name }, function (m) { tx._pending--; if (m.err) tx._abort(dexc(m.err.name, m.err.message)); else tx._schedule(); });
  }
}
class IDBIndex {
  constructor(store, name) { hidden(this, '_store', store); hidden(this, '_name', name); }
  get _def() { var d = this._store._def.indexes[this._name]; if (!d) throw dexc('InvalidStateError', 'The index has been deleted.'); return d; }
  get name() { return this._name; } get objectStore() { return this._store; }
  get keyPath() { return this._def.keyPath; } get unique() { return this._def.unique; } get multiEntry() { return this._def.multiEntry; }
  get(q) { return query(this._store, this._name, 'get', q, null, function (r) { return r.found ? decodeValue(r.v) : undefined; }); }
  getKey(q) { return query(this._store, this._name, 'getKey', q, null, function (r) { return r.found ? decKey(r.v) : undefined; }); }
  getAll(q, count) { return query(this._store, this._name, 'getAll', q, count, function (r) { return r.map(decodeValue); }); }
  getAllKeys(q, count) { return query(this._store, this._name, 'getAllKeys', q, count, function (r) { return r.map(decKey); }); }
  count(q) { return query(this._store, this._name, 'count', q, null, null); }
  openCursor(q, dir) { return openCursor(this._store, this._name, q, dir, false); }
  openKeyCursor(q, dir) { return openCursor(this._store, this._name, q, dir, true); }
}
function query(store, index, method, q, count, decodeFn) {
  if ((method === 'get' || method === 'getKey') && q === undefined) throw dexc('DataError', 'The parameter is not a valid key.');
  var args = { range: rangeArg(q), index: index };
  if (count !== undefined && count !== null) args.count = count >>> 0;
  var source = index ? store.index(index) : store;      // index() бросает NotFoundError для неизвестного индекса
  return store._tx._request(source, { store: store._name, m: method, args: args }, decodeFn);
}

// ------------------------------ курсоры ------------------------------- //
var DIRS = ['next', 'nextunique', 'prev', 'prevunique'];
var BATCH = 64;
class IDBCursor {
  constructor(source, store, index, req, dir, keysOnly, range) {
    hidden(this, '_source', source); hidden(this, '_store', store); hidden(this, '_index', index); hidden(this, '_req', req);
    hidden(this, '_dir', dir); hidden(this, '_keysOnly', keysOnly); hidden(this, '_range', range);
    hidden(this, '_buf', []); hidden(this, '_i', 0); hidden(this, '_last', null); hidden(this, '_more', true);
    hidden(this, '_got', false); hidden(this, '_row', null);
  }
  get source() { return this._source; } get direction() { return this._dir; }
  get key() { return this._row ? decKey(this._row.k) : undefined; }
  get primaryKey() { return this._row ? decKey(this._row.pk) : undefined; }
  get request() { return this._req; }
  _fetch(afterCb, lowerKey) {
    var self = this, tx = this._store._tx, args = { index: this._index, direction: this._dir, limit: BATCH, keysOnly: this._keysOnly, after: this._last, range: this._range };
    if (lowerKey !== undefined) {    // continue(key): сузить диапазон, чтобы не качать пропускаемое
      var r = this._range ? JSON.parse(JSON.stringify(this._range)) : { lower: null, upper: null, lowerOpen: false, upperOpen: false };
      if (this._dir.indexOf('prev') === 0) { r.upper = lowerKey; r.upperOpen = false; } else { r.lower = lowerKey; r.lowerOpen = false; }
      args.range = r;
    }
    tx._pending++;
    send({ t: 'idb', a: 'req', tx: tx._id, db: tx._db._name, rw: tx._mode !== 'readonly', store: this._store._name, m: 'cursor', args: args }, function (msg) {
      tx._pending--;
      if (tx._state === 'aborted') return;
      if (msg.err) { failRequest(self._req, dexc(msg.err.name, msg.err.message)); return; }
      self._buf = msg.r; self._i = 0; self._more = msg.r.length >= BATCH;
      afterCb();
    });
  }
  _deliver() {      // выдать текущую строку буфера (или конец) как результат запроса курсора
    var req = this._req, tx = this._store._tx;
    if (this._i >= this._buf.length) {
      if (this._more && this._last) { var self = this; this._fetch(function () { self._deliver(); }); return; }
      this._row = null; this._got = false; succeed(req, null); tx._schedule(); return;
    }
    this._row = this._buf[this._i]; this._last = this._row.pos; this._got = true;
    succeed(req, this);
    tx._schedule();
  }
  _step(n, targetKey, targetPk) {
    if (!this._got) throw dexc('InvalidStateError', 'The cursor is being iterated or has iterated past its end.');
    if (this._store._tx._state !== 'active') throw dexc('TransactionInactiveError', 'The transaction is not active.');
    var self = this, tx = this._store._tx, req = this._req;
    this._got = false; req._state = 'pending'; tx._pending++;
    this._i++;
    var skip = n - 1;
    Promise.resolve().then(function () {
      tx._pending--;
      if (tx._state === 'aborted') return;
      function advance() {
        // пропуск строк: advance(n) и continue(key)
        while (self._i < self._buf.length && (skip > 0 || (targetKey !== undefined && self._before(self._buf[self._i], targetKey, targetPk)))) { self._i++; if (skip > 0) skip--; }
        if (self._i >= self._buf.length && self._buf.length) self._last = self._buf[self._buf.length - 1].pos;   // позиция последней прочитанной строки
        if (self._i >= self._buf.length && self._more && self._last) { self._fetch(advance, targetKey === undefined ? undefined : encKey(targetKey)); return; }
        self._deliver();
      }
      advance();
    });
  }
  _before(row, key, pk) {   // строка стоит «раньше» цели continue(key) в направлении курсора?
    var c = cmpKeys(decKey(row.k), key), prev = this._dir.indexOf('prev') === 0;
    if (c === 0 && pk !== undefined) { var d = cmpKeys(decKey(row.pk), pk); return prev ? d > 0 : d < 0; }
    return prev ? c > 0 : c < 0;
  }
  continue(key) {
    if (key !== undefined) {
      encKey(key);
      if (!this._got) throw dexc('InvalidStateError', 'The cursor is being iterated or has iterated past its end.');
      var c = cmpKeys(key, decKey(this._row.k)), prev = this._dir.indexOf('prev') === 0;
      if (prev ? c >= 0 : c <= 0) throw dexc('DataError', "The parameter is less than or equal to this cursor's position.");
    }
    this._step(1, key, undefined);
  }
  continuePrimaryKey(key, primaryKey) { encKey(key); encKey(primaryKey); this._step(1, key, primaryKey); }
  advance(n) { n = Number(n) >>> 0; if (n === 0) throw new TypeError('A count argument with value 0 (zero) was supplied, must be greater than 0.'); this._step(n, undefined, undefined); }
  update(value) {
    if (this._store._tx._mode === 'readonly') throw dexc('ReadOnlyError', 'The transaction is read-only.');
    if (!this._got) throw dexc('InvalidStateError', 'The cursor is being iterated or has iterated past its end.');
    if (this._keysOnly) throw dexc('InvalidStateError', 'The cursor is a key cursor.');
    var def = this._store._def, pk = decKey(this._row.pk);
    if (def.keyPath !== null) {
      var cloned = cloneValue(value);
      return this._store._tx._request(this._store, { store: this._store._name, m: 'put', args: { value: cloned, key: null } }, decKey);
    }
    return this._store.put(value, pk);
  }
  delete() {
    if (this._store._tx._mode === 'readonly') throw dexc('ReadOnlyError', 'The transaction is read-only.');
    if (!this._got) throw dexc('InvalidStateError', 'The cursor is being iterated or has iterated past its end.');
    return this._store.delete(decKey(this._row.pk));
  }
}
class IDBCursorWithValue extends IDBCursor {
  get value() { return this._row && !this._keysOnly ? decodeValue(this._row.v) : undefined; }
}
function openCursor(store, indexName, q, dir, keysOnly) {
  dir = dir === undefined ? 'next' : String(dir);
  if (DIRS.indexOf(dir) < 0) throw new TypeError("The direction provided ('" + dir + "') is not a valid enum value of type IDBCursorDirection.");
  var tx = store._tx;
  if (tx._state !== 'active') throw dexc('TransactionInactiveError', 'The transaction is not active.');
  var source = indexName ? store.index(indexName) : store;
  var req = new IDBRequest(source, tx);
  req._state = 'pending'; tx._requests.push(req);
  var Cls = keysOnly ? IDBCursor : IDBCursorWithValue;
  var cursor = new Cls(source, store, indexName, req, dir, keysOnly, rangeArg(q));
  cursor._fetch(function () { cursor._deliver(); });      // _fetch сам учитывает запрос в tx._pending
  return req;
}

// ------------------------------ IDBFactory ---------------------------- //
class IDBFactory {
  open(name, version) {
    name = String(name);
    if (version !== undefined) {
      version = Number(version);
      if (!isFinite(version) || version < 1 || version > 9007199254740991) throw new TypeError("Failed to execute 'open' on 'IDBFactory': The version provided must be a positive integer.");
      version = Math.floor(version);
    }
    var req = new IDBOpenDBRequest();
    send({ t: 'idb', a: 'open', name: name, version: version === undefined ? null : version }, function (msg) {
      if (msg.err) { failOpen(req, dexc(msg.err.name, msg.err.message)); return; }
      var info = msg.r, db = new IDBDatabase(name, { version: info.upgrade ? info.oldVersion : info.version, conn: info.conn, stores: info.stores });
      conns.set(info.conn, db);
      hidden(db, '_openReq', req);
      if (!info.upgrade) { req._state = 'done'; req._result = db; req._tx = null; var ev = new Event('success'); stop(ev); fireOn(req, ev); return; }
      // другие соединения этой же страницы получают versionchange (а Python оповестит другие вкладки)
      conns.forEach(function (other) {
        if (other !== db && other._name === name && !other._closed) {
          var vc = new IDBVersionChangeEvent('versionchange', { oldVersion: info.oldVersion, newVersion: info.version }); fireOn(other, vc);
        }
      });
      db._version = info.version;
      var tx = new IDBTransaction(db, [], 'versionchange');
      tx._schemaBackup = JSON.parse(JSON.stringify(db._schema));
      db._upgradeTx = tx; req._tx = tx; req._state = 'done'; req._result = db;
      post({ t: 'idb', a: 'upgradeBegin', tx: tx._id, db: name, newVersion: info.version, conn: info.conn });
      tx._upgrade = function () {   // коммит upgrade-транзакции выполнен
        db._upgradeTx = null; req._tx = null;
        var done = new Event('complete'); stop(done); fireOn(tx, done);
        var ok = new Event('success'); stop(ok); fireOn(req, ok);
      };
      var up = new IDBVersionChangeEvent('upgradeneeded', { oldVersion: info.oldVersion, newVersion: info.version });
      fireOn(req, up);
      tx._schedule();
    });
    return req;
  }
  deleteDatabase(name) {
    name = String(name);
    var req = new IDBOpenDBRequest();
    conns.forEach(function (db) { if (db._name === name && !db._closed) fireOn(db, new IDBVersionChangeEvent('versionchange', { oldVersion: db._version, newVersion: null })); });
    send({ t: 'idb', a: 'deleteDatabase', name: name }, function (msg) {
      if (msg.err) { failOpen(req, dexc(msg.err.name, msg.err.message)); return; }
      req._state = 'done'; req._result = undefined;
      var ev = new IDBVersionChangeEvent('success', { oldVersion: msg.r.oldVersion, newVersion: null }); stop(ev); fireOn(req, ev);
    });
    return req;
  }
  databases() {
    return new Promise(function (resolve, reject) {
      send({ t: 'idb', a: 'databases' }, function (msg) { if (msg.err) reject(dexc(msg.err.name, msg.err.message)); else resolve(msg.r); });
    });
  }
  cmp(a, b) { return cmpKeys(decKey(encKey(a)), decKey(encKey(b))); }
}
function failOpen(req, error) {
  req._state = 'done'; req._error = error;
  var ev = new Event('error', { bubbles: true, cancelable: true }); stop(ev); fireOn(req, ev);
}

var classes = { IDBFactory: IDBFactory, IDBRequest: IDBRequest, IDBOpenDBRequest: IDBOpenDBRequest, IDBDatabase: IDBDatabase,
  IDBTransaction: IDBTransaction, IDBObjectStore: IDBObjectStore, IDBIndex: IDBIndex, IDBCursor: IDBCursor,
  IDBCursorWithValue: IDBCursorWithValue, IDBKeyRange: IDBKeyRange };
Object.keys(classes).forEach(function (n) { hidden(global, n, classes[n]); });
var factory = new IDBFactory();

// ================================================================== //
// Интерфейс для Python
// ================================================================== //
hidden(global, '__chimeraStorage', {
  init: function (snap) {
    state.persistent = !!snap.persistent; state.quota = snap.quota || state.quota;
    LS.api._load(snap.local); SS.api._load(snap.session);
    if (snap.idb) hidden(global, 'indexedDB', factory);
    else if ('indexedDB' in global) { try { delete global.indexedDB; } catch (e) {} }
    state.ready = true;
  },
  take: function () {
    if (Q.length === 0) return '';
    var out = JSON.stringify(Q); Q = []; return out;
  },
  deliver: function (list) {
    list.forEach(function (msg) {
      try {
        if (msg.id !== undefined) { var cb = pending.get(msg.id); pending.delete(msg.id); if (cb) cb(msg); }
        else if (msg.t === 'ls') {
          LS.api._apply(msg.k, msg.n, msg.clear);
          var ev = new StorageEvent('storage', { key: msg.clear ? null : msg.k, oldValue: msg.clear ? null : msg.o, newValue: msg.clear ? null : msg.n, url: msg.url, storageArea: LS.proxy });
          global.dispatchEvent(ev);
        } else if (msg.t === 'vc') {
          conns.forEach(function (db) {
            if (db._name === msg.db && !db._closed) fireOn(db, new IDBVersionChangeEvent('versionchange', { oldVersion: msg.old, newVersion: msg.new }));
          });
        }
      } catch (e) { report(e); }
    });
  },
});
})(globalThis);
"""
