(function () {
  var table = document.querySelector(".ledger");
  if (!table) return;

  var tbody = table.tBodies[0];
  var rows = Array.prototype.slice.call(tbody.querySelectorAll("tr.product-row")).map(function (row) {
    var next = row.nextElementSibling;
    return { row: row, advice: next && next.classList.contains("advice-row") ? next : null };
  });
  if (rows.length < 2) return;

  var headers = Array.prototype.slice.call(table.querySelectorAll("th[aria-sort]"));
  var mobileSelect = document.getElementById("sort-mobile");
  var mobileDir = document.getElementById("sort-dir");
  var current = { col: null, dir: 1 };

  function valueOf(row, col) {
    var cell = row.children[col];
    return cell ? cell.getAttribute("data-sort") || "" : "";
  }

  function sortBy(col, dir) {
    rows.sort(function (a, b) {
      var av = valueOf(a.row, col);
      var bv = valueOf(b.row, col);
      var cmp = col === 0 ? av.localeCompare(bv, "ru") : (parseFloat(av) || 0) - (parseFloat(bv) || 0);
      return cmp * dir;
    });
    rows.forEach(function (item) {
      tbody.appendChild(item.row);
      if (item.advice) tbody.appendChild(item.advice);
    });
    current.col = col;
    current.dir = dir;

    headers.forEach(function (th) {
      var btn = th.querySelector(".sort-btn");
      var active = btn && Number(btn.getAttribute("data-sort-col")) === col;
      th.setAttribute("aria-sort", active ? (dir === 1 ? "ascending" : "descending") : "none");
    });
    if (mobileSelect) mobileSelect.value = String(col);
    if (mobileDir) {
      mobileDir.setAttribute("data-dir", dir === 1 ? "asc" : "desc");
      mobileDir.textContent = dir === 1 ? "↑ по возрастанию" : "↓ по убыванию";
    }
  }

  headers.forEach(function (th) {
    var btn = th.querySelector(".sort-btn");
    if (!btn) return;
    btn.addEventListener("click", function () {
      var col = Number(btn.getAttribute("data-sort-col"));
      sortBy(col, current.col === col ? -current.dir : 1);
    });
  });

  if (mobileSelect) mobileSelect.addEventListener("change", function () {
    var col = Number(mobileSelect.value);
    sortBy(col, col === current.col ? current.dir : 1);
  });
  if (mobileDir) mobileDir.addEventListener("click", function () {
    var col = current.col === null && mobileSelect ? Number(mobileSelect.value) : (current.col || 0);
    sortBy(col, -current.dir);
  });
})();
