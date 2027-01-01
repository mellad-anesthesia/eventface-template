(function () {
  var btn = document.getElementById("pk-login");
  var msg = document.getElementById("pk-msg");
  var csrfEl = document.getElementById("csrf");
  var csrf = csrfEl ? csrfEl.value : "";
  if (!btn) return;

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

  btn.addEventListener("click", function () {
    if (!window.PublicKeyCredential) { msg.textContent = "هذا المتصفح ما يدعم Face ID للمواقع."; return; }
    msg.textContent = "جاري التحضير…";
    fetch("/admin/passkey/login/options", { method: "POST", headers: { "X-CSRF-Token": csrf } })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (!j.ok) throw new Error(j.message || "تعذّر التحضير");
        var o = j.options;
        var pk = {
          challenge: b64uToBuf(o.challenge),
          rpId: o.rpId,
          timeout: o.timeout,
          userVerification: o.userVerification || "required",
          allowCredentials: (o.allowCredentials || []).map(function (c) {
            return { type: c.type, id: b64uToBuf(c.id), transports: c.transports };
          })
        };
        msg.textContent = "وافق على Face ID…";
        return navigator.credentials.get({ publicKey: pk });
      })
      .then(function (cred) {
        if (!cred) throw new Error("ما وصل المفتاح");
        var body = {
          id: cred.id, rawId: bufToB64u(cred.rawId), type: cred.type,
          response: {
            clientDataJSON: bufToB64u(cred.response.clientDataJSON),
            authenticatorData: bufToB64u(cred.response.authenticatorData),
            signature: bufToB64u(cred.response.signature),
            userHandle: cred.response.userHandle ? bufToB64u(cred.response.userHandle) : null
          },
          clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {}
        };
        return fetch("/admin/passkey/login/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
          body: JSON.stringify(body)
        }).then(function (r) { return r.json(); });
      })
      .then(function (j) {
        if (j && j.ok) { window.location.href = j.redirect || "/admin"; return; }
        msg.textContent = "تعذّر الدخول: " + ((j && j.message) || "خطأ");
      })
      .catch(function (e) { msg.textContent = "تعذّر الدخول بـ Face ID: " + e.message; });
  });
})();
