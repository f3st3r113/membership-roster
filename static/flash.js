// Notices (.flash) fade away after a few seconds (notice_seconds in config.yaml; 0 keeps them).
(function () {
  var seconds = parseInt(document.currentScript.dataset.seconds, 10);
  if (!(seconds > 0)) return;
  document.querySelectorAll(".flash").forEach(function (el) {
    setTimeout(function () {
      el.style.transition = "opacity .6s, max-height .6s, margin .6s, padding .6s, border-width .6s";
      el.style.overflow = "hidden";
      el.style.maxHeight = el.offsetHeight + "px";
      void el.offsetHeight;  // let the browser register the starting height
      el.style.opacity = "0";
      el.style.maxHeight = "0";
      el.style.marginBottom = "0";
      el.style.paddingTop = el.style.paddingBottom = "0";
      el.style.borderWidth = "0";
      setTimeout(function () { el.remove(); }, 700);
    }, seconds * 1000);
  });
})();
