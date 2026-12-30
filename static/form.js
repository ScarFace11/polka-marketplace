(function () {
  function cleanDecimal(raw) {
    var out = "";
    var hasSeparator = false;
    for (var i = 0; i < raw.length; i++) {
      var ch = raw.charAt(i);
      if (ch >= "0" && ch <= "9") out += ch;
      else if ((ch === "," || ch === ".") && !hasSeparator) { out += ch; hasSeparator = true; }
    }
    return out;
  }

  function cleanInteger(raw) {
    return raw.replace(/[^0-9]/g, "");
  }

  // Числовые поля: буквы и лишние разделители отбрасываются сразу при вводе/вставке.
  function cleanNumeric(input) {
    var mode = input.getAttribute("inputmode");
    if (mode !== "decimal" && mode !== "numeric") return;
    var raw = input.value;
    var cleaned = mode === "numeric" ? cleanInteger(raw) : cleanDecimal(raw);
    if (cleaned === raw) return;
    var pos = input.selectionStart == null ? raw.length : input.selectionStart;
    var before = raw.slice(0, pos);
    var caret = mode === "numeric" ? cleanInteger(before).length : cleanDecimal(before).length;
    input.value = cleaned;
    try { input.setSelectionRange(caret, caret); } catch (e) { /* некоторые типы input не поддерживают каретку */ }
  }

  document.querySelectorAll('input[inputmode="decimal"], input[inputmode="numeric"]').forEach(function (input) {
    input.addEventListener("input", function () { cleanNumeric(input); });
  });

  var historyForm = document.querySelector(".history-form");
  if (historyForm) {
    var historyQty = historyForm.querySelector('input[name="sold_qty"]');
    var historyRevenue = document.getElementById("history-revenue");
    var historyPrice = parseFloat(String(historyForm.dataset.price || "0").replace(",", ".")) || 0;
    var updateHistoryRevenue = function () {
      if (!historyQty || !historyRevenue) return;
      var qty = parseInt(historyQty.value || "0", 10) || 0;
      var parts = (historyPrice * qty).toFixed(2).split(".");
      historyRevenue.value = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, "\u00a0") + "," + parts[1] + " ₽";
    };
    if (historyQty) historyQty.addEventListener("input", updateHistoryRevenue);
    updateHistoryRevenue();
    document.querySelectorAll(".month-edit[data-month]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var monthInput = historyForm.querySelector('input[name="month"]');
        if (monthInput) monthInput.value = btn.dataset.month || "";
        if (historyQty) {
          historyQty.value = btn.dataset.qty || "";
          historyQty.focus();
          historyQty.select();
          updateHistoryRevenue();
        }
        var submit = historyForm.querySelector('button[type="submit"]');
        if (submit) submit.textContent = "Сохранить изменения";
        historyForm.scrollIntoView({ behavior: "smooth", block: "center" });
      });
    });
  }

  var form = document.getElementById("product-form");
  if (!form) return;

  var calcUrl = form.dataset.calcUrl;
  var tips = {};
  document.querySelectorAll("[data-tip-for]").forEach(function (el) {
    tips[el.dataset.tipFor] = el;
  });
  var liveBadge = document.querySelector("[data-live-badge]");

  var hints = {};
  var seed = document.getElementById("initial-hints");
  if (seed) {
    try { hints = JSON.parse(seed.textContent) || {}; } catch (e) { hints = {}; }
  }
  var activeField = null;
  var seq = 0;
  var timer = null;

  function setMetric(name, value) {
    if (value === undefined) return;
    document.querySelectorAll('[data-bind="' + name + '"]').forEach(function (el) {
      el.textContent = value;
    });
  }

  function setLive(ok) {
    if (!liveBadge) return;
    liveBadge.textContent = ok ? "онлайн" : "нет связи";
    liveBadge.classList.toggle("offline", !ok);
  }

  function render(payload) {
    var m = payload.metrics || {};
    [
      "revenue", "commission", "cost_total", "logistics_total", "ad_spend",
      "margin", "ad_share", "unit_profit", "price_after_commission",
      "daily_sales", "stock_days", "avg_monthly_revenue", "break_even_price",
    ].forEach(function (key) { setMetric(key, m[key]); });

    document.querySelectorAll('[data-bind="profit"]').forEach(function (el) {
      el.textContent = m.profit;
      el.classList.toggle("neg", !!m.profit_neg);
      el.classList.toggle("pos", !m.profit_neg);
    });

    var rec = document.querySelector("[data-recommendation]");
    if (rec && payload.recommendation) {
      rec.textContent = payload.recommendation.text;
      rec.className = "recommendation recommendation-" + payload.recommendation.level;
    }

    var list = document.getElementById("advice-list");
    if (list) {
      list.innerHTML = "";
      (payload.advice || []).forEach(function (a) {
        var li = document.createElement("li");
        li.className = "signal signal-" + a.level;
        li.textContent = a.text;
        list.appendChild(li);
      });
    }

    hints = payload.hints || {};
    updateTip();
  }

  function updateTip() {
    Object.keys(tips).forEach(function (key) { tips[key].classList.remove("visible"); });
    if (!activeField) return;
    var el = tips[activeField];
    var text = hints[activeField];
    if (el && text) {
      el.textContent = text;
      el.classList.add("visible");
    }
  }

  function refresh() {
    var data = {};
    new FormData(form).forEach(function (value, key) {
      if (key !== "photo" && key !== "remove_photo") data[key] = value;
    });
    var mySeq = ++seq;
    fetch(calcUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data)
    })
      .then(function (r) { return r.ok ? r.json() : Promise.reject(new Error("HTTP " + r.status)); })
      .then(function (payload) {
        if (mySeq !== seq) return;
        setLive(true);
        render(payload);
      })
      .catch(function () {
        if (mySeq === seq) setLive(false);
      });
  }

  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(refresh, 120);
  }

  form.addEventListener("input", function (e) {
    if (e.target.name !== "photo" && e.target.name !== "active") schedule();
  });
  form.addEventListener("change", function (e) {
    if (e.target.name !== "photo" && e.target.name !== "remove_photo" && e.target.name !== "active") schedule();
  });

  // Переключатель «В продаже» в карточке сохраняется сразу и не уводит с карточки.
  var activeInput = form.querySelector('input[name="active"]');
  var activeUrl = form.dataset.activeUrl;
  var activeError = document.getElementById("active-error");
  if (activeInput && activeUrl) {
    activeInput.addEventListener("change", function () {
      var desired = activeInput.checked;
      activeInput.disabled = true;
      if (activeError) {
        activeError.hidden = true;
        activeError.textContent = "";
      }
      var payload = new FormData();
      payload.append("active", desired ? "1" : "0");
      fetch(activeUrl, { method: "POST", body: payload, headers: { "X-Requested-With": "fetch" } })
        .then(function (r) {
          if (r.ok) return null;
          return r.json().catch(function () { return {}; }).then(function (body) {
            throw new Error(body.error || "Не удалось сохранить статус товара (HTTP " + r.status + ").");
          });
        })
        .then(function () { window.location.reload(); })
        .catch(function (err) {
          activeInput.checked = !desired;
          activeInput.disabled = false;
          if (activeError) {
            activeError.textContent = err && err.message ? err.message : "Не удалось сохранить статус товара.";
            activeError.hidden = false;
          }
        });
    });
  }

  form.querySelectorAll("input[name]:not([type=file]):not([type=checkbox])").forEach(function (input) {
    input.addEventListener("focus", function () {
      activeField = input.name;
      if (input.value === "0") input.select();
      updateTip();
    });
    input.addEventListener("blur", function () {
      if (activeField === input.name) {
        activeField = null;
        updateTip();
      }
    });
  });

  // Фото: превью до сохранения и быстрая проверка файла (сервер проверяет повторно).
  var photoInput = document.getElementById("photo-input");
  var photoPreview = document.getElementById("photo-preview");
  var photoError = document.getElementById("photo-error");
  var removePhoto = form.querySelector('input[name="remove_photo"]');
  var allowedExt = /\.(jpe?g|png|webp|gif)$/i;
  var maxPhotoBytes = 5 * 1024 * 1024;

  if (photoInput) {
    photoInput.addEventListener("change", function () {
      if (photoError) photoError.textContent = "";
      var file = photoInput.files && photoInput.files[0];
      if (!file) return;
      if (!allowedExt.test(file.name)) {
        if (photoError) photoError.textContent = "Подходят только JPG, PNG, WEBP или GIF.";
        photoInput.value = "";
        return;
      }
      if (file.size > maxPhotoBytes) {
        if (photoError) photoError.textContent = "Файл больше 5 МБ — выберите фото поменьше.";
        photoInput.value = "";
        return;
      }
      if (removePhoto) removePhoto.checked = false;
      var reader = new FileReader();
      reader.onload = function () {
        if (photoPreview) photoPreview.src = reader.result;
      };
      reader.readAsDataURL(file);
    });
  }

  if (removePhoto) {
    removePhoto.addEventListener("change", function () {
      if (!photoPreview) return;
      if (removePhoto.checked) {
        if (photoInput) photoInput.value = "";
        if (photoError) photoError.textContent = "";
        photoPreview.src = photoPreview.dataset.placeholder;
      } else {
        photoPreview.src = photoPreview.dataset.original;
      }
    });
  }
})();
