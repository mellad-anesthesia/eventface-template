(function () {
  "use strict";
  // الإعدادات تُقرأ من كتلة JSON: سياسة CSP تمنع أي سكربت مضمّن (script-src 'self')
  var CFG = (function () {
    var el = document.getElementById("page-config");
    if (!el) return {};
    try { return JSON.parse(el.textContent || "{}") || {}; } catch (e) { return {}; }
  })();
  var EVENT_ID = CFG.event_id;
  var start = document.getElementById("start");
  var loading = document.getElementById("loading");
  var results = document.getElementById("results");
  var empty = document.getElementById("empty");
  var errorBox = document.getElementById("error");
  var grid = document.getElementById("grid");
  var gridMaybe = document.getElementById("grid-maybe");
  var maybeBlock = document.getElementById("maybe-block");
  var resultNote = document.getElementById("result-note");
  var resultTitle = document.getElementById("result-title");
  var btnAll = document.getElementById("btn-all");
  var indexLine = document.getElementById("index-line");
  var emptyMsg = document.getElementById("empty-msg");
  var errorMsg = document.getElementById("error-msg");
  var camInput = document.getElementById("file-camera");
  var galInput = document.getElementById("file-gallery");
  var all = [start, loading, results, empty, errorBox];

  function show(el) {
    all.forEach(function (x) { x.classList.add("hidden"); });
    el.classList.remove("hidden");
    window.scrollTo(0, 0);
  }

  function countLabel(n) {
    if (n === 1) return "صورة واحدة";
    if (n === 2) return "صورتان";
    if (n >= 3 && n <= 10) return n + " صور";
    return n + " صورة";
  }

  // تصغير السيلفي في الهاتف قبل الرفع: أسرع على شبكة الموبايل
  function downscale(file) {
    return new Promise(function (resolve) {
      try {
        var img = new Image();
        var url = URL.createObjectURL(file);
        img.onload = function () {
          var max = 1400;
          var w = img.naturalWidth, h = img.naturalHeight;
          var s = Math.min(1, max / Math.max(w, h));
          var c = document.createElement("canvas");
          c.width = Math.round(w * s);
          c.height = Math.round(h * s);
          c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
          URL.revokeObjectURL(url);
          if (c.toBlob) {
            c.toBlob(function (b) { resolve(b || file); }, "image/jpeg", 0.9);
          } else {
            resolve(file);
          }
        };
        img.onerror = function () { URL.revokeObjectURL(url); resolve(file); };
        img.src = url;
      } catch (e) { resolve(file); }
    });
  }

  function tileWrap(p) {
      var wrap = document.createElement("div");
      wrap.className = "tile-wrap";
      var a = document.createElement("a");
      a.className = "tile";
      a.href = p.download;
      a.setAttribute("download", "");
      a.rel = "noopener";
      var img = document.createElement("img");
      img.src = p.thumb;
      img.loading = "lazy";
      img.alt = "";
      var tag = document.createElement("span");
      tag.className = "dl";
      tag.textContent = "تحميل";
      a.appendChild(img);
      a.appendChild(tag);
      var share = document.createElement("button");
      share.type = "button";
      share.className = "share-btn";
      share.textContent = "شارك";
      share.addEventListener("click", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        doShare(p);
      });
      if (typeof p.score === "number") {
        var chip = document.createElement("span");
        chip.className = "score-chip";
        chip.textContent = p.score.toFixed(2);
        wrap.appendChild(chip);
      }
      wrap.appendChild(a);
      wrap.appendChild(share);
      return wrap;
  }

  function render(data) {
    var items = data.photos || [];
    var strong = items.filter(function (p) { return p.group !== "maybe"; });
    var maybe = items.filter(function (p) { return p.group === "maybe"; });
    resultTitle.textContent = strong.length
      ? "وجدنا لك " + countLabel(strong.length)
      : "يمكن تكون هذي صورك";
    if (data.note) {
      resultNote.textContent = data.note;
      resultNote.classList.remove("hidden");
    } else {
      resultNote.textContent = "";
      resultNote.classList.add("hidden");
    }
    grid.innerHTML = "";
    strong.forEach(function (p) { grid.appendChild(tileWrap(p)); });
    gridMaybe.innerHTML = "";
    maybe.forEach(function (p) { gridMaybe.appendChild(tileWrap(p)); });
    if (maybe.length) { maybeBlock.classList.remove("hidden"); }
    else { maybeBlock.classList.add("hidden"); }
    window.LAST_PHOTOS = items;
    var storyBtn = document.getElementById("btn-story");
    if (storyBtn) storyBtn.classList.toggle("hidden", !(data.photos && data.photos.length));
    if (data.count > 1 && data.zip) {
      btnAll.textContent = "تحميل الكل (" + data.count + " صورة)";
      btnAll.href = data.zip;
      btnAll.classList.remove("hidden");
    } else {
      btnAll.classList.add("hidden");
    }
    show(results);
    showProgress();
  }

  function toast(msg) {
    var t = document.getElementById("toast");
    if (!t) {
      t = document.createElement("div");
      t.id = "toast";
      t.className = "toast";
      document.body.appendChild(t);
    }
    t.textContent = msg;
    t.classList.add("show");
    clearTimeout(toast._h);
    toast._h = setTimeout(function () { t.classList.remove("show"); }, 2600);
  }

  function shareNow(opts) {
    // لا await قبل navigator.share: آيفون يلغي النداء إذا ضاع سياق الضغطة
    if (!navigator.share) {
      if (navigator.clipboard && navigator.clipboard.writeText && opts.url) {
        navigator.clipboard.writeText(opts.url).then(function () {
          toast("تم نسخ الرابط");
        }).catch(function () { toast("انسخ الرابط من شريط العنوان"); });
      } else {
        toast("انسخ الرابط من شريط العنوان");
      }
      return;
    }
    var payload = { title: (window.CFG && CFG.brand) || "EventFace", text: opts.text || "" };
    if (opts.url) payload.url = opts.url;
    if (opts.files && opts.files.length && navigator.canShare && navigator.canShare({ files: opts.files })) {
      payload.files = opts.files;
    }
    try {
      var pr = navigator.share(payload);
      if (pr && pr.catch) pr.catch(function () {});
    } catch (e) { /* أغلق المستخدم الورقة */ }
  }

  function siteLine() {
    var name = CFG.event_name || "";
    return name ? name + " — " + location.host : location.host;
  }

  function blobToFile(blob, name) {
    try { return new File([blob], name, { type: blob.type || "image/jpeg" }); }
    catch (e) { return null; }
  }

  function doShare(p) {
    // مشاركة رابط الصورة الواحدة، فوراً وبلا انتظار
    shareNow({ text: siteLine(), url: new URL(p.download, location.origin).href });
  }


  // ---------- مشاركة النتيجة: صورة جاهزة للستوري، تُصنع على جوال الضيف ----------
  var storyBlob = null;
  var storyUrl = null;

  function loadImage(src) {
    return new Promise(function (resolve) {
      var im = new Image();
      im.onload = function () { resolve(im); };
      im.onerror = function () { resolve(null); };
      im.src = src;
    });
  }

  function roundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  function drawCover(ctx, img, x, y, w, h) {
    var scale = Math.max(w / img.width, h / img.height);
    var dw = img.width * scale, dh = img.height * scale;
    ctx.save();
    roundRect(ctx, x, y, w, h, 26);
    ctx.clip();
    ctx.drawImage(img, x + (w - dw) / 2, y + (h - dh) / 2, dw, dh);
    ctx.restore();
  }

  function buildStory(photos) {
    var W = 1080, H = 1920;
    var c = document.createElement("canvas");
    c.width = W; c.height = H;
    var ctx = c.getContext("2d");
    ctx.fillStyle = "#f6efe2";
    ctx.fillRect(0, 0, W, H);

    var name = CFG.event_name || "";
    ctx.fillStyle = "#1f1a12";
    ctx.textAlign = "center";
    ctx.font = "800 60px 'Segoe UI','Noto Kufi Arabic',Tahoma,sans-serif";
    ctx.fillText(name, W / 2, 150);

    var picks = photos.slice(0, 4);
    var top = 240, gap = 24, cols = picks.length === 1 ? 1 : 2;
    var rows = picks.length <= 2 ? 1 : 2;
    var areaW = W - 120, areaH = 900;
    var cw = (areaW - gap * (cols - 1)) / cols;
    var ch = (areaH - gap * (rows - 1)) / rows;

    Promise.all(picks.map(function (p) { return loadImage(p.thumb); })).then(function (imgs) {
      imgs.forEach(function (im, i) {
        if (!im) return;
        var r = Math.floor(i / cols), col = i % cols;
        var x = 60 + col * (cw + gap);
        var y = top + r * (ch + gap);
        if (picks.length === 1) { x = 60; y = top; cw = areaW; ch = areaH; }
        drawCover(ctx, im, x, y, cw, ch);
      });

      ctx.textAlign = "center";
      ctx.fillStyle = "#1f1a12";
      ctx.font = "800 56px 'Segoe UI','Noto Kufi Arabic',Tahoma,sans-serif";
      ctx.fillText("لاقِ صورك بثواني", W / 2, 1300);

      ctx.fillStyle = "#6a5a3c";
      ctx.font = "600 40px 'Segoe UI','Noto Kufi Arabic',Tahoma,sans-serif";
      ctx.fillText(CFG.brand || "EventFace", W / 2, 1390);

      ctx.fillStyle = "#b4562f";
      ctx.font = "700 34px 'Segoe UI','Noto Kufi Arabic',Tahoma,sans-serif";
      ctx.fillText(location.host, W / 2, 1450);

      c.toBlob(function (blob) {
        storyBlob = blob;
        if (storyUrl) URL.revokeObjectURL(storyUrl);
        storyUrl = URL.createObjectURL(blob);
        var img = document.getElementById("story-preview");
        if (img) img.src = storyUrl;
      }, "image/jpeg", 0.92);
    });
  }

  function openStory(photos) {
    var modal = document.getElementById("story-modal");
    if (!modal) return;
    modal.classList.remove("hidden");
    if (!storyBlob) buildStory(photos);
  }

  function closeStory() {
    var modal = document.getElementById("story-modal");
    if (modal) modal.classList.add("hidden");
  }

  function shareStory() {
    var files = [];
    if (storyBlob) {
      var f = blobToFile(storyBlob, "story.jpg");
      if (f) files.push(f);
    }
    shareNow({ text: siteLine(), url: CFG.site_url || (location.origin + "/"), files: files });
  }

  function saveStory() {
    if (!storyUrl) return;
    var a = document.createElement("a");
    a.href = storyUrl;
    a.download = "story.jpg";
    document.body.appendChild(a);
    a.click();
    a.remove();
    toast("نزّلنا الصورة. انشرها من حسابك إن حبيت.");
  }

  function wireStory() {
    var btn = document.getElementById("btn-story");
    if (btn) btn.addEventListener("click", function () { openStory(window.LAST_PHOTOS || []); });
    var close = document.getElementById("story-close");
    if (close) close.addEventListener("click", closeStory);
    var sh = document.getElementById("story-share");
    if (sh) sh.addEventListener("click", shareStory);
    var sv = document.getElementById("story-save");
    if (sv) sv.addEventListener("click", saveStory);
    var modal = document.getElementById("story-modal");
    if (modal) modal.addEventListener("click", function (e) { if (e.target === modal) closeStory(); });
  }

  function showProgress() {
    if (!indexLine) return;
    fetch(CFG.progress || "/api/progress", { headers: { "Accept": "application/json" } })
      .then(function (r) { return r.json(); })
      .then(function (p) {
        if (!p || !p.ok || !p.total || p.indexed >= p.total) {
          indexLine.classList.add("hidden");
          return;
        }
        indexLine.textContent = "جاري فهرسة الصور… (" + p.indexed + " من " + p.total + ")";
        indexLine.classList.remove("hidden");
      })
      .catch(function () { indexLine.classList.add("hidden"); });
  }

  function send(file) {
    if (!file) return;
    show(loading);
    downscale(file).then(function (blob) {
      // الجسم الخام بدل multipart: لا يُكتب السيلفي في ملف مؤقت على القرص
      return fetch(CFG.api || "/api/match", {
        method: "POST",
        body: blob,
        headers: { "Accept": "application/json", "Content-Type": blob.type || "image/jpeg" }
      });
    }).then(function (r) {
      return r.json().then(function (j) { return { status: r.status, body: j }; });
    }).then(function (res) {
      var j = res.body || {};
      if (!j.ok) {
        errorMsg.textContent = j.message || "تعذر إكمال البحث.";
        show(errorBox);
        return;
      }
      if (!j.count) {
        // لو كان بالسيلفي أكثر من وجه نقول بأي وجه بحثنا، حتى لو ما طلعت نتيجة
        emptyMsg.textContent = j.note || j.message ||
          "جرّب صورة أوضح: الوجه كامل، إضاءة جيدة، وبدون أشخاص آخرين في الصورة.";
        show(empty);
        return;
      }
      render(j);
    }).catch(function () {
      errorMsg.textContent = "تعذر الاتصال. تحقق من الشبكة ثم أعد المحاولة.";
      show(errorBox);
    });
  }

  wireStory();
  if (CFG.demo_match) {
    render(CFG.demo_match);
    if (CFG.demo_modal) setTimeout(function () { openStory(window.LAST_PHOTOS || []); }, 400);
  }

  function onPick(input) {
    input.addEventListener("change", function () {
      var f = input.files && input.files[0];
      input.value = "";
      send(f);
    });
  }

  document.getElementById("btn-camera").addEventListener("click", function () { camInput.click(); });
  document.getElementById("btn-gallery").addEventListener("click", function () { galInput.click(); });
  document.getElementById("btn-again").addEventListener("click", function () { show(start); });
  document.getElementById("btn-retry").addEventListener("click", function () { show(start); });
  document.getElementById("btn-error-retry").addEventListener("click", function () { show(start); });
  onPick(camInput);
  onPick(galInput);
})();
