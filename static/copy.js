(function () {
  "use strict";
  var toast = null;
  var timer = null;

  function showToast(msg) {
    if (!toast) {
      toast = document.createElement("div");
      toast.className = "toast";
      document.body.appendChild(toast);
    }
    toast.textContent = msg;
    toast.classList.add("show");
    if (timer) clearTimeout(timer);
    timer = setTimeout(function () { toast.classList.remove("show"); }, 1800);
  }

  function fallback(text) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-1000px";
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    document.body.removeChild(ta);
    return ok;
  }

  function copy(text) {
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        showToast("تم النسخ");
      }, function () {
        showToast(fallback(text) ? "تم النسخ" : "تعذّر النسخ، انسخه بيدك");
      });
    } else {
      showToast(fallback(text) ? "تم النسخ" : "تعذّر النسخ، انسخه بيدك");
    }
  }

  document.addEventListener("click", function (ev) {
    var el = ev.target && ev.target.closest ? ev.target.closest("[data-copy]") : null;
    if (!el) return;
    ev.preventDefault();
    copy(el.getAttribute("data-copy") || "");
  });
})();
