/* Stock-take scanning (#95, Task X3; docs/RECS-LABELS-SPEC.md call 14). Adds the camera to the scanning page: the back
   camera is read every 250 ms with jsQR; each new code is posted to the page's /seen form with fetch, which asks for
   JSON. A code seen again within 3 seconds is ignored. The server decides what a code is (only this register's short
   link counts) and answers with a message, shown in the polite live region. The typed form works without this file.
   Text goes in with textContent only. */
(function () {
  "use strict";

  var FRAME_MS = 250;
  var IGNORE_MS = 3000;
  var RECENT = 10;

  var form = document.querySelector("form[data-seen-form]");
  var camera = document.querySelector("[data-camera]");
  if (!form || !camera) {
    return;
  }
  var video = camera.querySelector("[data-video]");
  var startButton = camera.querySelector("[data-start]");
  var stopButton = camera.querySelector("[data-stop]");
  var message = camera.querySelector("[data-scan-result]");
  var recent = document.querySelector("[data-recent]");
  var counts = {
    found: document.querySelector("[data-found-count]"),
    wrong: document.querySelector("[data-wrong-count]"),
    total: document.querySelector("[data-total-count]")
  };
  var csrfField = form.querySelector("input[name='csrf_token']");
  var canvas = document.createElement("canvas");
  var context = canvas.getContext("2d", { willReadFrequently: true });

  var stream = null;
  var timer = null;
  var busy = false;
  var starting = false; // the camera has been asked for and has not answered yet (#406)
  var lastPosted = new Map(); // code text -> time it was last posted
  var known = new Map(); // asset tag -> true, for the tags already in the list

  Array.prototype.forEach.call(recent.querySelectorAll("li[data-tag]"), function (item) {
    known.set(item.getAttribute("data-tag"), true);
  });

  function say(text) {
    message.textContent = text;
  }

  function secure() {
    return window.isSecureContext && navigator.mediaDevices && typeof navigator.mediaDevices.getUserMedia === "function";
  }

  function addRecent(tag, name) {
    var empty = recent.querySelector("[data-empty]");
    if (empty) {
      empty.parentNode.removeChild(empty);
    }
    var item = document.createElement("li");
    item.setAttribute("data-tag", tag);
    var code = document.createElement("b");
    code.textContent = tag;
    var label = document.createElement("span");
    label.textContent = name || "";
    var when = document.createElement("span");
    when.className = "muted";
    when.textContent = "scanned just now";
    item.appendChild(code);
    item.appendChild(document.createTextNode(" "));
    item.appendChild(label);
    item.appendChild(document.createTextNode(" "));
    item.appendChild(when);
    recent.insertBefore(item, recent.firstChild);
    while (recent.children.length > RECENT) {
      recent.removeChild(recent.lastChild);
    }
  }

  function show(data) {
    say(data.message || "");
    if (!data.ok) {
      return;
    }
    Object.keys(counts).forEach(function (key) {
      if (typeof data[key] === "number" && counts[key]) {
        counts[key].textContent = String(data[key]);
      }
    });
    if (data.tag && !known.has(data.tag)) {
      known.set(data.tag, true);
      addRecent(data.tag, data.name);
    }
  }

  function post(code) {
    busy = true;
    var body = new URLSearchParams();
    body.set("code", code);
    body.set("csrf_token", csrfField.value);
    fetch(form.getAttribute("action"), {
      method: "POST",
      body: body,
      headers: { "Accept": "application/json" },
      credentials: "same-origin"
    }).then(function (response) {
      var type = response.headers.get("content-type") || "";
      if (type.indexOf("application/json") === -1) {
        throw new Error("The register did not answer with JSON.");
      }
      return response.json();
    }).then(show).catch(function () {
      say("The register did not answer. Type the tag instead.");
    }).then(function () {
      busy = false;
    });
  }

  function scanFrame() {
    if (busy || !context || video.readyState < 2 || !video.videoWidth || typeof window.jsQR !== "function") {
      return;
    }
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    context.drawImage(video, 0, 0, canvas.width, canvas.height);
    var pixels = context.getImageData(0, 0, canvas.width, canvas.height);
    var found = window.jsQR(pixels.data, pixels.width, pixels.height);
    if (!found || typeof found.data !== "string" || found.data === "") {
      return;
    }
    var now = Date.now();
    var last = lastPosted.get(found.data);
    if (last !== undefined && now - last < IGNORE_MS) {
      return;
    }
    lastPosted.set(found.data, now);
    if (lastPosted.size > 200) {
      lastPosted.forEach(function (time, text) {
        if (now - time >= IGNORE_MS) {
          lastPosted["delete"](text);
        }
      });
    }
    post(found.data);
  }

  function stop() {
    if (timer !== null) {
      window.clearInterval(timer);
      timer = null;
    }
    if (stream) {
      stream.getTracks().forEach(function (track) {
        track.stop();
      });
      stream = null;
    }
    video.srcObject = null;
    startButton.hidden = false;
    stopButton.hidden = true;
    say("The camera is stopped.");
  }

  function start() {
    if (starting || stream) {
      return;
    }
    if (!secure()) {
      say("The camera works only on a secure (HTTPS) address. Type the tag instead.");
      return;
    }
    if (typeof window.jsQR !== "function") {
      say("The code reader did not load. Type the tag instead.");
      return;
    }
    if (!context) {
      say("This browser cannot read the camera picture. Type the tag instead.");
      return;
    }
    say("Asking for the camera.");
    starting = true;
    navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" }, audio: false }).then(function (media) {
      starting = false;
      stream = media;
      video.srcObject = media;
      startButton.hidden = true;
      stopButton.hidden = false;
      say("Point the camera at a label's QR code.");
      timer = window.setInterval(scanFrame, FRAME_MS);
      return video.play();
    }).catch(function () {
      starting = false;
      if (stream) {
        stop();
      }
      say("The camera is not available: it was refused, or this device has none. Type the tag instead.");
    });
  }

  camera.hidden = false;
  if (!secure()) {
    say("The camera works only on a secure (HTTPS) address. Type the tag instead.");
  }
  startButton.addEventListener("click", start);
  stopButton.addEventListener("click", stop);
  window.addEventListener("pagehide", function () {
    if (stream) {
      stop();
    }
  });
})();
