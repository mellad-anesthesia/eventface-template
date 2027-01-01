(function () {
  "use strict";
  var box = document.getElementById("job");
  if (!box) return;
  var url = box.getAttribute("data-status");
  var text = document.getElementById("job-text");
  var bar = document.getElementById("job-bar");

  function startIndex(form) {
    if (!form) return;
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      fetch(form.action, { method: "POST", body: new FormData(form), headers: { "Accept": "application/json" } })
        .then(function (r) { return r.json(); })
        .then(function (j) { if (!j.ok) { alert(j.message || "تعذر بدء الفهرسة"); } })
        .catch(function () { alert("تعذر الاتصال."); });
    });
  }
  startIndex(document.getElementById("index-form"));
  startIndex(document.getElementById("reindex-form"));

  function tick() {
    fetch(url, { headers: { "Accept": "application/json" } })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (!j || !j.ok) return;
        if (!j.total) { text.textContent = "ما فيه صور في الفهرس بعد."; return; }
        var pct = j.total ? Math.round(100 * j.indexed / j.total) : 0;
        text.textContent = (j.indexing ? "جاري الفهرسة — " : "خلصت الفهرسة — ") +
          j.indexed + "/" + j.total + " صورة، " + j.faces + " وجه" +
          (j.message ? " — " + j.message : "");
        if (bar) bar.style.width = pct + "%";
      })
      .catch(function () {});
  }
  tick();
  setInterval(tick, 3000);
})();
