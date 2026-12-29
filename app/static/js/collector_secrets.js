/* On-site passwords for collector-run connections (2.55.0; docs/COLLECTOR-SPEC.md, design calls 10 and 11). FINAL.
 *
 * A form marked data-collector-key (base64 of the collector's uncompressed P-256 public key), data-collector-kid (its
 * key id) and data-connection-id holds password inputs marked data-collector-secret="<field>". Those inputs have no
 * name, so the browser never posts them. On submit each filled one is encrypted here, the envelope goes into a hidden
 * input named collector_secret__<field>, the plain input is cleared, and the form is then sent.
 *
 * Envelope: ECDH P-256 with a fresh key per field, HKDF-SHA-256 (random 32-byte salt) to an AES-256-GCM key, random
 * 96-bit IV; info and associated data "assizio-collector-secret/v1|<kid>|<connection id>|<field>".
 * collector/assizio_collector/envelope.py decrypts it on the collector; the register cannot.
 */
(function () {
  "use strict";

  function b64(bytes) {
    var text = "";
    var view = new Uint8Array(bytes);
    for (var i = 0; i < view.length; i++) { text += String.fromCharCode(view[i]); }
    return btoa(text);
  }

  function unb64(text) {
    var raw = atob(text);
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) { out[i] = raw.charCodeAt(i); }
    return out;
  }

  async function encryptField(plain, keyB64, kid, connectionId, field) {
    var subtle = window.crypto.subtle;
    var context = new TextEncoder().encode(
      "assizio-collector-secret/v1|" + kid + "|" + connectionId + "|" + field);
    var collectorKey = await subtle.importKey("raw", unb64(keyB64), { name: "ECDH", namedCurve: "P-256" },
      false, []);
    var ephemeral = await subtle.generateKey({ name: "ECDH", namedCurve: "P-256" }, true, ["deriveBits"]);
    var shared = await subtle.deriveBits({ name: "ECDH", public: collectorKey }, ephemeral.privateKey, 256);
    var hkdfKey = await subtle.importKey("raw", shared, "HKDF", false, ["deriveKey"]);
    var salt = window.crypto.getRandomValues(new Uint8Array(32));
    var iv = window.crypto.getRandomValues(new Uint8Array(12));
    var aesKey = await subtle.deriveKey({ name: "HKDF", hash: "SHA-256", salt: salt, info: context }, hkdfKey,
      { name: "AES-GCM", length: 256 }, false, ["encrypt"]);
    var ct = await subtle.encrypt({ name: "AES-GCM", iv: iv, additionalData: context, tagLength: 128 }, aesKey,
      new TextEncoder().encode(plain));
    var epk = await subtle.exportKey("raw", ephemeral.publicKey);
    return JSON.stringify({ v: 1, alg: "ECDH-P256+HKDF-SHA256+A256GCM", kid: kid, epk: b64(epk),
      salt: b64(salt), iv: b64(iv), ct: b64(ct) });
  }

  function showProblem(form, message) {
    var box = form.querySelector("[data-collector-problem]");
    if (box) {
      box.textContent = message;
      box.hidden = false;
      box.focus();
    }
  }

  async function sealAndSend(form) {
    var keyB64 = form.getAttribute("data-collector-key");
    var kid = form.getAttribute("data-collector-kid");
    var connectionId = form.getAttribute("data-connection-id");
    var inputs = form.querySelectorAll("input[data-collector-secret]");
    // Encrypt every field first; the inputs and hidden fields change only once all of them succeeded (#400).
    var sealed = [];
    for (var i = 0; i < inputs.length; i++) {
      var input = inputs[i];
      var val = input.hasAttribute("data-preserve-whitespace") ? input.value : input.value.trim();
      if (!val) { continue; }
      var field = input.getAttribute("data-collector-secret");
      sealed.push({ input: input, field: field,
        envelope: await encryptField(val, keyB64, kid, connectionId, field) });
    }
    for (var j = 0; j < inputs.length; j++) {
      if (inputs[j].hasAttribute("name")) { inputs[j].removeAttribute("name"); }  // never post the plain text
    }
    for (var k = 0; k < sealed.length; k++) {
      var hidden = form.querySelector('input[type="hidden"][name="collector_secret__' + sealed[k].field + '"]');
      if (!hidden) {
        hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = "collector_secret__" + sealed[k].field;
        form.appendChild(hidden);
      }
      hidden.value = sealed[k].envelope;
      sealed[k].input.value = "";
    }
    form.setAttribute("data-collector-sealed", "1");
    HTMLFormElement.prototype.submit.call(form);
  }

  function wire(form) {
    if (form.getAttribute("data-collector-wired")) { return; }
    form.setAttribute("data-collector-wired", "1");
    var note = form.querySelector("[data-collector-js-note]");
    if (note) { note.hidden = true; }
    form.addEventListener("submit", function (event) {
      if (form.getAttribute("data-collector-sealed")) { return; }
      event.preventDefault();
      if (form.getAttribute("data-collector-busy")) { return; }  // a second click while sealing is ignored
      if (!window.crypto || !window.crypto.subtle || !form.getAttribute("data-collector-key")) {
        showProblem(form, "This browser cannot encrypt the passwords, so nothing was saved. Use a current browser.");
        return;
      }
      form.setAttribute("data-collector-busy", "1");
      sealAndSend(form).catch(function () {
        form.removeAttribute("data-collector-busy");
        showProblem(form, "The passwords could not be encrypted, so nothing was saved. Reload the page and try again.");
      });
    });
  }

  // Back/forward cache: a restored page keeps the sealed mark, which would skip sealing newly typed passwords (#400).
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) { return; }
    var forms = document.querySelectorAll("form[data-collector-key]");
    for (var i = 0; i < forms.length; i++) {
      forms[i].removeAttribute("data-collector-sealed");
      forms[i].removeAttribute("data-collector-busy");
      var stale = forms[i].querySelectorAll('input[type="hidden"][name^="collector_secret__"]');
      for (var n = 0; n < stale.length; n++) { stale[n].remove(); }  // never resend an old envelope
    }
  });

  function start() {
    var forms = document.querySelectorAll("form[data-collector-key]");
    for (var i = 0; i < forms.length; i++) { wire(forms[i]); }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
  window.AssizioCollectorSecrets = { encryptField: encryptField };
})();
