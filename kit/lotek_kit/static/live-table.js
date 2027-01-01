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

    function fill(entry) {
      entry.tr.textContent = "";
      visible().forEach(function (item) {
        var cell = entry.tr.insertCell();
        var value = entry.data[item.key];
        var text = value === null || value === undefined ? "" : String(value);
        var href = item.hrefKey ? entry.data[item.hrefKey] : null;
        cell.className = item.nowrap ? "lk-nowrap" : item.wide ? "lk-wide" : "";
        if (typeof href === "string" && /^\/(?![\/\\])/.test(href)) {
          cell.appendChild(el("a", "", text || "Open")).href = href;
        } else {
          cell.textContent = text;
        }
      });
    }

    /** Put the rows in order and move only those that are out of place, so focus and selection stay. */
    function draw() {
      var sorted = Array.from(rows.values()).sort(function (a, b) {
        return compare(a.data[state.sort.key], b.data[state.sort.key], state.sort.dir) || a.arrival - b.arrival;
      });
      sorted.slice(0, shown).forEach(function (entry, i) {
        if (body.rows[i] !== entry.tr) body.insertBefore(entry.tr, body.rows[i] || null);
      });
      while (body.rows.length > Math.min(shown, sorted.length)) body.deleteRow(-1);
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
        if (!entry) {
          entry = { arrival: arrivals++, tr: el("tr") };
          rows.set(data.id, entry);
        } else if (JSON.stringify(entry.data) === JSON.stringify(data)) {
          return; // an unchanged row keeps its nodes, and the reader's selection in them
        }
        entry.data = data;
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
