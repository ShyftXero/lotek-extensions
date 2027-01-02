/* lotek-kit: a table whose rows arrive while somebody reads it.
 *
 * Core's data-table.js snapshots the <tbody> at load, so it cannot take a live row. This one is fed
 * through upsert() and replace(), and sorting, column order, hidden columns, focus and text selection
 * survive every update. The column choice is kept in localStorage under `storageKey`.
 *
 * It fetches nothing and it trusts nothing: every value reaches the page as text. A column can only
 * name another field of the row that holds a same-origin path, and that field becomes the link.
 *
 * Load reorder.js first. The column list uses its drag and its arrow buttons.
 */
(function (global) {
  "use strict";

  var PAGE = 500;

  /* ---------------------------------------------------------------- model layer (pure) */

  /** Saved state made to fit the columns of today: unknown keys go, new columns join at the end. */
  function restore(saved, columns, defaultSort) {
    var keys = columns.map(function (column) { return column.key; });
    function known(list) {
      return (Array.isArray(list) ? list : []).filter(function (key, i, all) {
        return keys.indexOf(key) >= 0 && all.indexOf(key) === i;
      });
    }
    var from = saved && typeof saved === "object" ? saved : {};
    var order = known(from.order);
    var hidden = Array.isArray(from.hidden)
      ? known(from.hidden)
      : columns.filter(function (column) { return column.hidden; }).map(function (column) { return column.key; });
    if (hidden.length === keys.length) hidden = [];
    var sort = from.sort && keys.indexOf(from.sort.key) >= 0 ? from.sort : defaultSort;
    return {
      order: order.concat(keys.filter(function (key) { return order.indexOf(key) < 0; })),
      hidden: hidden,
      sort: { key: sort.key, dir: sort.dir === "desc" ? "desc" : "asc" }
    };
  }

  /** Numbers as numbers, the rest as text, and an empty value last in both directions. */
  function compare(a, b, dir) {
    var emptyA = a === null || a === undefined || a === "";
    var emptyB = b === null || b === undefined || b === "";
    if (emptyA || emptyB) return emptyA === emptyB ? 0 : emptyA ? 1 : -1;
    var result = typeof a === "number" && typeof b === "number" ? a - b : String(a).localeCompare(String(b));
    return dir === "desc" ? -result : result;
  }

  /* ------------------------------------------------------------------------- DOM layer */

  function el(tag, className, text) {
    var node = global.document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function button(className, text, onClick) {
    var node = el("button", className, text);
    node.type = "button";
    node.addEventListener("click", onClick);
    return node;
  }

  function load(key) {
    try { return JSON.parse(global.localStorage.getItem(key)); } catch (ignored) { return null; }
  }

  function save(key, state) {
    try { global.localStorage.setItem(key, JSON.stringify(state)); } catch (ignored) { /* private window */ }
  }

  /**
   * options:
   *   storageKey   where this table's column choice is kept (required)
   *   columns      [{key, label, hidden, nowrap, wide, hrefKey}]. `hrefKey` names the row field with the link.
   *                `wide` keeps long text readable on a narrow screen.
   *   defaultSort  {key, dir}
   *   label        the table's accessible name
   *
   * Every row needs a unique `id`. Returns {upsert(rows), replace(rows), message(text)}: `upsert` adds
   * and updates, `replace` also removes every row that is not in `rows`, and `message` is what an empty table
   * says (loading, nothing yet, an error).
   */
  function mount(container, options) {
    var columns = options.columns;
    var state = restore(load(options.storageKey), columns, options.defaultSort);
    var rows = new Map();
    var arrivals = 0;
    var shown = PAGE;

    var bar = el("div", "lk-table-bar");
    var count = el("span", "lk-table-count");
    var menu = el("details", "lk-columns");
    var list = el("ul");
    menu.appendChild(el("summary", "", "Columns"));
    menu.appendChild(list);
    bar.appendChild(count);
    bar.appendChild(menu);
    var scroll = el("div", "lk-table-scroll");
    var table = el("table", "lk-table");
    table.setAttribute("aria-label", options.label);
    var head = table.createTHead().insertRow();
    var body = table.createTBody();
    var message = el("div", "lk-table-message", "Loading…");
    message.setAttribute("role", "status");
    scroll.appendChild(table);
    scroll.appendChild(message);
    var more = button("btn lk-table-more", "", function () { shown += PAGE; draw(); });
    [bar, scroll, more].forEach(function (node) { container.appendChild(node); });

    function column(key) {
      return columns.find(function (item) { return item.key === key; });
    }

    function visible() {
      return state.order.filter(function (key) { return state.hidden.indexOf(key) < 0; }).map(column);
    }

    /** What a cell shows: its text, and its link when the row has a same-origin path for it. */
    function content(item, data) {
      var value = data[item.key];
      var href = item.hrefKey ? data[item.hrefKey] : null;
      return {
        text: value === null || value === undefined ? "" : String(value),
        href: typeof href === "string" && /^\/(?![\/\\])/.test(href) ? href : null
      };
    }

    function write(cell, want) {
      var focused = cell.contains(global.document.activeElement);
      cell.textContent = want.href ? "" : want.text;
      if (want.href) cell.appendChild(el("a", "", want.text || "Open")).href = want.href;
      if (!focused) return;
      if (!want.href) cell.tabIndex = -1; // the host had put something focusable here: stay at this place
      (cell.firstElementChild || cell).focus({ preventScroll: true });
    }

    function fill(entry) {
      entry.tr.textContent = "";
      visible().forEach(function (item) {
        var cell = entry.tr.insertCell();
        cell.className = item.nowrap ? "lk-nowrap" : item.wide ? "lk-wide" : "";
        write(cell, content(item, entry.data));
      });
    }

    /** Write only the cells that differ, so the rest of the row keeps its nodes, focus and selection. */
    function update(entry, data) {
      visible().forEach(function (item, i) {
        var was = content(item, entry.data);
        var want = content(item, data);
        if (was.text !== want.text || was.href !== want.href) write(entry.tr.cells[i], want);
      });
      entry.data = data;
    }

    /** The place of the row that holds the focus, or else the selection. -1 if none does. */
    function readersRow(trs) {
      var selection = global.getSelection();
      var nodes = [global.document.activeElement, selection.isCollapsed ? null : selection.anchorNode];
      var at = nodes.map(function (node) {
        return trs.findIndex(function (tr) { return tr.contains(node); });
      });
      return at[0] >= 0 ? at[0] : at[1];
    }

    /** Put the rows in order. A moved row loses focus and selection, so the others move around the reader's. */
    function draw() {
      var sorted = Array.from(rows.values()).sort(function (a, b) {
        return compare(a.data[state.sort.key], b.data[state.sort.key], state.sort.dir) || a.arrival - b.arrival;
      });
      var trs = sorted.slice(0, shown).map(function (entry) { return entry.tr; });
      var wanted = new Set(trs);
      Array.from(body.rows).forEach(function (tr) { if (!wanted.has(tr)) tr.remove(); });
      var still = readersRow(trs);
      for (var i = trs.length - 1, next = null; i >= 0; next = trs[i--]) {
        if (i !== still && (!trs[i].parentNode || trs[i].nextSibling !== next)) body.insertBefore(trs[i], next);
      }
      count.textContent = sorted.length + (sorted.length === 1 ? " row" : " rows");
      message.hidden = sorted.length > 0;
      more.hidden = sorted.length <= shown;
      more.textContent = "Show more (" + (sorted.length - shown) + " not shown)";
    }

    function drawHead() {
      head.textContent = "";
      visible().forEach(function (item) {
        var th = el("th");
        th.scope = "col";
        th.dataset.key = item.key;
        th.appendChild(button("lk-table-sort", item.label, function () {
          var again = state.sort.key === item.key && state.sort.dir === "asc";
          state.sort = { key: item.key, dir: again ? "desc" : "asc" };
          save(options.storageKey, state);
          markSort();
          draw();
        }));
        head.appendChild(th);
      });
      markSort();
    }

    function markSort() {
      Array.from(head.cells).forEach(function (th) {
        var active = th.dataset.key === state.sort.key;
        th.setAttribute("aria-sort", !active ? "none" : state.sort.dir === "desc" ? "descending" : "ascending");
      });
    }

    function columnsChanged() {
      save(options.storageKey, state);
      drawHead();
      drawMenu();
      rows.forEach(fill);
    }

    function drawMenu() {
      list.textContent = "";
      state.order.forEach(function (key, index) {
        var li = el("li");
        li.dataset.id = key;
        li.draggable = true;
        var label = el("label");
        var box = el("input");
        box.type = "checkbox";
        box.checked = state.hidden.indexOf(key) < 0;
        box.disabled = box.checked && visible().length === 1; // a table without a column shows nothing
        box.addEventListener("change", function () {
          state.hidden = state.hidden.filter(function (other) { return other !== key; });
          if (!box.checked) state.hidden.push(key);
          columnsChanged();
          list.children[index].querySelector("input").focus();
        });
        label.appendChild(box);
        label.appendChild(global.document.createTextNode(" " + column(key).label));
        li.appendChild(label);
        li.appendChild(global.lotekReorder.arrows({
          index: index,
          length: state.order.length,
          labelUp: "Move " + column(key).label + " earlier",
          labelDown: "Move " + column(key).label + " later",
          onMove: function (delta) {
            state.order = global.lotekReorder.moveItem(state.order, index, delta);
            columnsChanged();
            var buttons = list.children[index + delta].querySelectorAll("button");
            var same = buttons[delta < 0 ? 0 : 1];
            (same.disabled ? buttons[delta < 0 ? 1 : 0] : same).focus();
          }
        }));
        list.appendChild(li);
      });
    }

    global.lotekReorder.attach(list, {
      itemSelector: "li",
      onMove: function (move) { state.order = move.order; columnsChanged(); }
    });
    drawHead();
    drawMenu();
    draw();

    function upsert(incoming) {
      incoming.forEach(function (data) {
        var entry = rows.get(data.id);
        if (entry) return update(entry, data);
        entry = { arrival: arrivals++, tr: el("tr"), data: data };
        rows.set(data.id, entry);
        fill(entry);
      });
      draw();
    }

    return {
      upsert: upsert,
      replace: function (all) {
        var ids = new Set(all.map(function (data) { return data.id; }));
        rows.forEach(function (entry, id) {
          if (ids.has(id)) return;
          entry.tr.remove();
          rows.delete(id);
        });
        upsert(all);
      },
      message: function (text) { message.textContent = text; }
    };
  }

  global.lotekLiveTable = Object.freeze({ mount: mount, restore: restore, compare: compare });
})(this);
