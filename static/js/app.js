/* Small progressive enhancements — the app works without JavaScript. */
(function () {
  "use strict";

  // Dismiss flash messages via the close button, and auto-hide success/info after 12s.
  document.querySelectorAll(".flash-stack .alert").forEach(function (alertEl) {
    var closeBtn = alertEl.querySelector(".alert-close");
    if (closeBtn) {
      closeBtn.addEventListener("click", function () {
        alertEl.remove();
      });
    }
    if (alertEl.classList.contains("alert-success") || alertEl.classList.contains("alert-info")) {
      window.setTimeout(function () {
        alertEl.classList.add("is-hiding");
        window.setTimeout(function () {
          alertEl.remove();
        }, 450);
      }, 12000);
    }
  });

  // Confirmation prompt for destructive forms.
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (!window.confirm(form.getAttribute("data-confirm"))) {
        event.preventDefault();
      }
    });
  });

  // OTP inputs: digits only.
  document.querySelectorAll("input.otp-input").forEach(function (input) {
    input.addEventListener("input", function () {
      input.value = input.value.replace(/\D+/g, "").slice(0, 6);
    });
    // Auto-submit when both visible OTP inputs are filled.
    input.addEventListener("input", function () {
      var form = input.form;
      if (!form) return;
      var inputs = Array.prototype.slice.call(form.querySelectorAll("input.otp-input"));
      var filled = inputs.every(function (el) {
        return el.value.length === 6;
      });
      if (filled && input.value.length === 6) {
        form.submit();
      }
    });
  });

  // Slot hold countdown on the OTP verification page.
  var timer = document.querySelector("[data-hold-expires]");
  if (timer) {
    var remaining = parseInt(timer.getAttribute("data-hold-expires"), 10) || 0;
    var output = timer.querySelector("strong");
    var expiredNote = document.querySelector("[data-hold-expired]");
    var render = function () {
      if (remaining <= 0) {
        if (output) output.textContent = "expired";
        if (expiredNote) expiredNote.hidden = false;
        return false;
      }
      var minutes = Math.floor(remaining / 60);
      var seconds = remaining % 60;
      if (output) {
        output.textContent =
          (minutes < 10 ? "0" : "") + minutes + ":" + (seconds < 10 ? "0" : "") + seconds;
      }
      return true;
    };
    render();
    var tick = window.setInterval(function () {
      remaining -= 1;
      if (!render()) window.clearInterval(tick);
    }, 1000);
  }

  // Copy-to-clipboard buttons: <button data-copy="#selector">.
  document.querySelectorAll("[data-copy]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var target = document.querySelector(btn.getAttribute("data-copy"));
      if (!target) return;
      var text = target.value || target.textContent || "";
      var done = function () {
        var original = btn.textContent;
        btn.textContent = "Copied";
        window.setTimeout(function () {
          btn.textContent = original;
        }, 1600);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, function () {});
      }
    });
  });
})();
