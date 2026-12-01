// Keeps a running search or upload up to date without reloading the page every
// few seconds (which would reset forms the user is filling in elsewhere).
(function () {
  var body = document.body;
  if (!body.dataset.busy) return;
  var signature = body.dataset.sig;
  setInterval(function () {
    fetch("/progress", { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data) return;
        if (data.sig !== signature) { location.reload(); return; }  // something finished or appeared
        Object.keys(data.live).forEach(function (key) {
          var el = document.querySelector('[data-live="' + key + '"]');
          if (el) el.textContent = data.live[key];
        });
      })
      .catch(function () {});
  }, 2000);
})();
