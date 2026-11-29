// "Send Forms": open a window to tick which forms to send, then post the choice.
(function () {
  var btn = document.getElementById("send-forms-btn"), dlg = document.getElementById("send-forms-dialog");
  if (!btn || !dlg || !dlg.showModal) return;
  var list = document.getElementById("sfd-list"), to = document.getElementById("sfd-to");
  var msg = document.getElementById("sfd-msg"), send = document.getElementById("sfd-send");

  function sync() {
    send.disabled = !list.querySelector("input[type=checkbox]:checked");
  }

  btn.addEventListener("click", function () {
    list.textContent = "Loading…"; msg.textContent = ""; to.textContent = ""; send.disabled = true;
    dlg.showModal();
    fetch(btn.dataset.url, {credentials: "same-origin", headers: {Accept: "application/json"}})
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.error) { list.textContent = ""; msg.textContent = d.error; return; }
        to.textContent = d.email ? "To: " + d.name + " <" + d.email + ">" : "";
        if (!d.email) msg.textContent = "This member has no saved e-mail address. Add one, click Save, then try again.";
        list.textContent = "";
        d.templates.forEach(function (t) {
          var label = document.createElement("label"), box = document.createElement("input");
          label.className = "check";
          box.type = "checkbox"; box.name = "template"; box.value = t.ref; box.checked = true;
          box.addEventListener("change", sync);
          label.appendChild(box);
          label.appendChild(document.createTextNode(" " + t.name));
          if (t.history) {
            var h = document.createElement("span");
            h.className = "hint"; h.textContent = "  (" + t.history + ")";
            label.appendChild(h);
          }
          list.appendChild(label);
        });
        send.disabled = !d.email;
        if (d.email) sync();
      })
      .catch(function () { list.textContent = ""; msg.textContent = "Could not load the forms. Try again."; });
  });
  document.getElementById("sfd-cancel").addEventListener("click", function () { dlg.close(); });
})();
