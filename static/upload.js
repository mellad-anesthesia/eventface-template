(function () {
  var csrf = document.getElementById("csrf").value;
  var gateFile = document.getElementById("gate-file");
  var gateBtn = document.getElementById("gate-btn");
  var gateMsg = document.getElementById("gate-msg");
  var gateOk = document.getElementById("gate-ok");
  var gateBox = document.getElementById("gate-box");
  var gateReset = document.getElementById("gate-reset");
  var card = document.getElementById("upload-card");
  var pickBtn = document.getElementById("pick-btn");
  var photoInput = document.getElementById("photo-input");
  var upBar = document.getElementById("up-bar");
  var upStatus = document.getElementById("up-status");
  var upResult = document.getElementById("up-result");
  var upErrors = document.getElementById("up-errors");
  var pkBtn = document.getElementById("pk-btn");
  var pkMsg = document.getElementById("pk-msg");

  function openGate() {
    gateOk.classList.remove("hidden");
    card.style.opacity = "1";
    card.style.pointerEvents = "auto";
  }

  // ---------- قفل الوجه ----------
  gateBtn.addEventListener("click", function () { gateFile.click(); });

  gateFile.addEventListener("change", function () {
    if (!gateFile.files || !gateFile.files[0]) return;
    gateMsg.textContent = "جاري التحقق…";
    var fd = new FormData();
    fd.append("selfie", gateFile.files[0]);
    fetch("/admin/upload/gate", { method: "POST", body: fd, headers: { "X-CSRF-Token": csrf } })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        gateMsg.textContent = j.message || "";
        if (j.ok) { openGate(); gateBox.classList.add("hidden"); }
      })
      .catch(function () { gateMsg.textContent = "تعذّر الاتصال. جرّب مرة ثانية."; })
      .then(function () { gateFile.value = ""; });
  });

  gateReset.addEventListener("click", function () {
    if (!confirm("يمسح بصمة وجهك المسجّلة، وبعدها أول سيلفي يسجّلها من جديد. متأكد؟")) return;
    var fd = new FormData();
    fetch("/admin/upload/face/reset", { method: "POST", body: fd, headers: { "X-CSRF-Token": csrf } })
      .then(function () { location.reload(); });
  });

  // ---------- رفع الصور ----------
  pickBtn.addEventListener("click", function () { photoInput.click(); });

  function uploadOne(file) {
    return new Promise(function (resolve) {
      var fd = new FormData();
      fd.append("photo", file);
      var xhr = new XMLHttpRequest();
      xhr.open("POST", "/admin/upload/photo");
      xhr.setRequestHeader("X-CSRF-Token", csrf);
      xhr.responseType = "json";
      xhr.timeout = 120000;
      xhr.onload = function () {
        var j = xhr.response || {};
        resolve({ file: file.name, ok: !!j.ok && xhr.status === 200, message: j.message || ("HTTP " + xhr.status), ms: j.ms });
      };
      xhr.onerror = function () { resolve({ file: file.name, ok: false, message: "تعذّر الاتصال" }); };
      xhr.ontimeout = function () { resolve({ file: file.name, ok: false, message: "انتهى الوقت" }); };
      xhr.send(fd);
    });
  }

  photoInput.addEventListener("change", function () {
    var files = Array.prototype.slice.call(photoInput.files || []);
    if (!files.length) return;
    var ok = 0, bad = [];
    upResult.classList.add("hidden");
    upErrors.classList.add("hidden");
    upBar.style.width = "0%";
    upStatus.textContent = "0 من " + files.length;

    var i = 0;
    function next() {
      if (i >= files.length) {
        upBar.style.width = "100%";
        upStatus.textContent = "خلص الرفع.";
        upResult.textContent = "أضفت " + ok + " صورة" + (bad.length ? "، وفشلت " + bad.length : "") +
          (ok ? ". الصور جاهزة للضيوف." : ".");
        upResult.classList.remove("hidden");
        if (bad.length) {
          upErrors.textContent = "ما انرفعت: " + bad.map(function (b) { return b.file + " (" + b.message + ")"; }).join("، ");
          upErrors.classList.remove("hidden");
        }
        photoInput.value = "";
        return;
      }
      var f = files[i];
      upStatus.textContent = "جاري رفع " + (i + 1) + " من " + files.length + " — " + f.name;
      uploadOne(f).then(function (res) {
        if (res.ok) { ok += 1; } else { bad.push(res); }
        i += 1;
        upBar.style.width = Math.round(100 * i / files.length) + "%";
        next();
      });
    }
    next();
  });

  // ---------- تسجيل Face ID ----------
  function b64uToBuf(s) {
    var pad = "=".repeat((4 - (s.length % 4)) % 4);
    var raw = atob((s + pad).replace(/-/g, "+").replace(/_/g, "/"));
    var buf = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) buf[i] = raw.charCodeAt(i);
    return buf.buffer;
  }
  function bufToB64u(buf) {
    var bytes = new Uint8Array(buf), s = "";
    for (var i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  pkBtn.addEventListener("click", function () {
    if (!window.PublicKeyCredential) { pkMsg.textContent = "هذا المتصفح ما يدعم Face ID للمواقع."; return; }
    pkMsg.textContent = "جاري التحضير…";
    fetch("/admin/passkey/register/options", { method: "POST", headers: { "X-CSRF-Token": csrf } })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (!j.ok) { throw new Error(j.message || "تعذّر التحضير"); }
        var o = j.options;
        var pk = {
          challenge: b64uToBuf(o.challenge),
          rp: o.rp,
          user: { id: b64uToBuf(o.user.id), name: o.user.name, displayName: o.user.displayName },
          pubKeyCredParams: o.pubKeyCredParams,
          timeout: o.timeout,
          attestation: o.attestation || "none",
          authenticatorSelection: o.authenticatorSelection,
          excludeCredentials: (o.excludeCredentials || []).map(function (c) {
            return { type: c.type, id: b64uToBuf(c.id), transports: c.transports };
          })
        };
        pkMsg.textContent = "وافق على Face ID…";
        return navigator.credentials.create({ publicKey: pk });
      })
      .then(function (cred) {
        if (!cred) throw new Error("ما وصل المفتاح");
        var body = {
          id: cred.id, rawId: bufToB64u(cred.rawId), type: cred.type,
          response: {
            clientDataJSON: bufToB64u(cred.response.clientDataJSON),
            attestationObject: bufToB64u(cred.response.attestationObject)
          },
          clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {}
        };
        return fetch("/admin/passkey/register/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
          body: JSON.stringify(body)
        }).then(function (r) { return r.json(); });
      })
      .then(function (j) {
        pkMsg.textContent = j && j.ok ? (j.message || "تم التسجيل.") : ("تعذّر: " + ((j && j.message) || "خطأ"));
      })
      .catch(function (e) { pkMsg.textContent = "تعذّر تسجيل Face ID: " + e.message; });
  });
})();
