// The colour picker and the hex text box are two views of one value. The text box is
// the field the server reads, so the form works without this file: it only keeps the
// two controls in step. Values are assigned through .value, never through markup.
//
// It also draws the accent preview under the colours as you type (2.28.0). The shades are
// worked out the way services/branding.accent_tokens() works them out on the server, step
// for step, so the preview shows what saving would give; tests/test_branding_preview.py runs
// both over random colours and expects the same values. The server still checks the colours
// and decides on save.
(function () {
  "use strict";

  var HEX = /^#[0-9a-fA-F]{6}$/;
  var MIN_CONTRAST = 4.5;

  // ---- the server's colour arithmetic (app/platform/services/branding.py), kept in the same order.
  function roundHalfEven(x) {
    // Python's round(): halves go to the even neighbour.
    var r = Math.round(x);
    if (Math.abs(x % 1) === 0.5 && r % 2 !== 0) {
      r -= 1;
    }
    return r;
  }

  function rgb(hex) {
    return [parseInt(hex.slice(1, 3), 16), parseInt(hex.slice(3, 5), 16), parseInt(hex.slice(5, 7), 16)];
  }

  function toHex(values) {
    return "#" + values.map(function (c) {
      var v = Math.max(0, Math.min(255, roundHalfEven(c)));
      return (v < 16 ? "0" : "") + v.toString(16);
    }).join("");
  }

  function luminance(hex) {
    var c = rgb(hex).map(function (v) {
      var s = v / 255;
      return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  }

  function contrast(a, b) {
    var la = luminance(a);
    var lb = luminance(b);
    var hi = Math.max(la, lb);
    var lo = Math.min(la, lb);
    return (hi + 0.05) / (lo + 0.05);
  }

  function mixRgb(a, b, t) {
    var ra = rgb(a);
    var rb = rgb(b);
    return toHex([0, 1, 2].map(function (i) { return ra[i] + (rb[i] - ra[i]) * t; }));
  }

  function ensureContrast(fg, bg, target, toward) {
    for (var step = 0; step < 51; step += 1) {
      var candidate = mixRgb(fg, toward, step / 50);
      if (contrast(candidate, bg) >= target) {
        return candidate;
      }
    }
    return toward;
  }

  function toLinear(c) {
    return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  }

  function fromLinear(c) {
    return c <= 0.0031308 ? 12.92 * c : 1.055 * Math.pow(Math.max(c, 0), 1 / 2.4) - 0.055;
  }

  function hexToOklab(hex) {
    var c = rgb(hex).map(function (v) { return toLinear(v / 255); });
    var l = Math.pow(0.4122214708 * c[0] + 0.5363325363 * c[1] + 0.0514459929 * c[2], 1 / 3);
    var m = Math.pow(0.2119034982 * c[0] + 0.6806995451 * c[1] + 0.1073969566 * c[2], 1 / 3);
    var s = Math.pow(0.0883024619 * c[0] + 0.2817188376 * c[1] + 0.6299787005 * c[2], 1 / 3);
    return [
      0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
      1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
      0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s
    ];
  }

  function oklabToLinear(lab) {
    var l = Math.pow(lab[0] + 0.3963377774 * lab[1] + 0.2158037573 * lab[2], 3);
    var m = Math.pow(lab[0] - 0.1055613458 * lab[1] - 0.0638541728 * lab[2], 3);
    var s = Math.pow(lab[0] - 0.0894841775 * lab[1] - 1.2914855480 * lab[2], 3);
    return [
      4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
      -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
      -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s
    ];
  }

  function oklabToHex(lab) {
    return toHex(oklabToLinear(lab).map(function (c) { return fromLinear(c) * 255; }));
  }

  var DEG_TO_RAD = Math.PI / 180;
  var RAD_TO_DEG = 180 / Math.PI;

  function oklchToHex(L, C, h) {
    for (var i = 0; i < 60; i += 1) {
      var lab = [L, C * Math.cos(h * DEG_TO_RAD), C * Math.sin(h * DEG_TO_RAD)];
      var fits = oklabToLinear(lab).every(function (c) { return c >= -0.0005 && c <= 1.0005; });
      if (fits) {
        return oklabToHex(lab);
      }
      C *= 0.95;
    }
    return oklabToHex([L, 0, 0]);
  }

  function hexToOklch(hex) {
    var lab = hexToOklab(hex);
    var h = (Math.atan2(lab[2], lab[1]) * RAD_TO_DEG) % 360;
    if (h < 0) {
      h += 360;
    }
    return [lab[0], Math.hypot(lab[1], lab[2]), h];
  }

  function mixOklab(a, b, t) {
    var la = hexToOklab(a);
    var lb = hexToOklab(b);
    return oklabToHex([0, 1, 2].map(function (i) { return la[i] + (lb[i] - la[i]) * t; }));
  }

  var LIGHT_SURFACE = "#ffffff";
  var DARK_SURFACE = oklchToHex(0.225, 0.04, 295);
  var LIGHT_INK_TARGET = oklchToHex(0.2, 0.05, 293);
  var DARK_ON_ACCENT = oklchToHex(0.22, 0.06, 293);
  var NEAR_WHITE = oklchToHex(0.98, 0.0, 0);

  // {token: [light, dark]}, as accent_tokens() returns it.
  function accentTokens(primary) {
    var p = primary.toLowerCase();
    var black = "#000000";
    var white = "#ffffff";
    var tintL = mixOklab(LIGHT_SURFACE, p, 0.11);
    var tintStrongL = mixOklab(LIGHT_SURFACE, p, 0.18);
    var inkL = ensureContrast(mixOklab(p, LIGHT_INK_TARGET, 0.22), tintStrongL, MIN_CONTRAST, black);
    var hoverL = ensureContrast(mixOklab(p, LIGHT_INK_TARGET, 0.14), white, MIN_CONTRAST, black);
    var lch = hexToOklch(p);
    var accentD = oklchToHex(0.80, lch[1] * 0.6, lch[2]);
    var tintD = null;
    var tintStrongD = null;
    for (var step = 0; step < 51; step += 1) {
      var candidate = mixRgb(accentD, white, step / 50);
      var tint = mixOklab(DARK_SURFACE, candidate, 0.20);
      var tintStrong = mixOklab(DARK_SURFACE, candidate, 0.30);
      if (contrast(candidate, DARK_SURFACE) >= MIN_CONTRAST &&
          contrast(candidate, tintStrong) >= MIN_CONTRAST &&
          contrast(DARK_ON_ACCENT, candidate) >= MIN_CONTRAST) {
        accentD = candidate;
        tintD = tint;
        tintStrongD = tintStrong;
        break;
      }
    }
    if (tintD === null) {
      accentD = white;
      tintD = mixOklab(DARK_SURFACE, white, 0.20);
      tintStrongD = mixOklab(DARK_SURFACE, white, 0.30);
    }
    var hoverD = mixOklab(accentD, NEAR_WHITE, 0.14);
    return {
      "--accent": [p, accentD],
      "--accent-hover": [hoverL, hoverD],
      "--accent-ink": [inkL, accentD],
      "--accent-tint": [tintL, tintD],
      "--accent-tint-strong": [tintStrongL, tintStrongD],
      "--on-accent": [white, DARK_ON_ACCENT]
    };
  }

  function ratioText(ratio) {
    // Rounded down, as the server words it, so 4.49 never reads as 4.5.
    return (Math.floor(ratio * 100) / 100).toFixed(2) + ":1";
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { accentTokens: accentTokens, contrast: contrast, ratioText: ratioText };
  }
  if (typeof document === "undefined") {
    return;
  }

  // ---- the page
  function syncTo(target, value) {
    // A colour input only accepts a complete hex colour; while the text box holds a
    // half-typed value the picker stays where it is.
    if (target.type === "color" && !HEX.test(value)) {
      return;
    }
    if (target.value !== value) {
      target.value = value;
    }
  }

  document.querySelectorAll("[data-colour-pair]").forEach(function (field) {
    var partner = document.getElementById(field.getAttribute("data-colour-pair"));
    if (!partner || partner === field) {
      return;
    }
    field.addEventListener("input", function () {
      syncTo(partner, field.value);
    });
  });

  var live = document.querySelector("[data-brand-live]");
  var primary = document.getElementById("primary");
  if (!live || !primary) {
    return;
  }
  var themes = { light: live.querySelector("[data-brand-theme=light]"), dark: live.querySelector("[data-brand-theme=dark]") };
  var note = live.querySelector("[data-brand-note]");

  function draw() {
    var value = primary.value.trim();
    if (!HEX.test(value)) {
      note.textContent = "Type a # and six digits to see the preview.";
      note.classList.remove("is-short");
      return;
    }
    var pairs = accentTokens(value);
    Object.keys(pairs).forEach(function (token) {
      themes.light.style.setProperty(token, pairs[token][0]);
      themes.dark.style.setProperty(token, pairs[token][1]);
    });
    var ratio = contrast("#ffffff", value.toLowerCase());
    if (ratio >= MIN_CONTRAST) {
      note.textContent = "White text on this colour: " + ratioText(ratio) + ". The register checks it again when you save.";
      note.classList.remove("is-short");
    } else {
      note.textContent = "White text on this colour: " + ratioText(ratio) + ". It needs 4.5:1, so this colour would not be saved.";
      note.classList.add("is-short");
    }
  }

  ["primary", "primary_picker"].forEach(function (id) {
    var field = document.getElementById(id);
    if (field) {
      field.addEventListener("input", draw);
    }
  });
  live.hidden = false;
  draw();
})();
