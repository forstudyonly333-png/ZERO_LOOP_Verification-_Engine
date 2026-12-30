// Mobile gate scanner using html5-qrcode.
// Sends each scanned QR token to /api/gate/scan (atomic check on server).
// If the network fails, it shows "NOT VERIFIED" — never green.
(function () {
  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const resultBox = document.getElementById("gate-result");
  const titleEl = document.getElementById("gate-title");
  const idLineEl = document.getElementById("gate-id-line");
  const nameEl = document.getElementById("gate-name");
  const yearEl = document.getElementById("gate-year");
  const msgEl = document.getElementById("gate-msg");
  const enteredCountEl = document.getElementById("entered-count");
  const startBtn = document.getElementById("start-scan-btn");
  const nextBtn = document.getElementById("next-scan-btn");
  const lookupForm = document.getElementById("lookup-form");
  const lookupInput = document.getElementById("lookup-student-id");

  let scanner = null;
  let busy = false;
  let lastToken = "";
  let lastTime = 0;

  function showResult(data) {
    resultBox.className = "gate-result show gate-" + (data.result || "INVALID");
    titleEl.textContent = data.title || "NOT VERIFIED";
    if (data.student) {
      idLineEl.textContent = data.student.student_id + " | " + data.student.branch;
      nameEl.textContent = data.student.name;
      yearEl.textContent = "Year " + data.student.year + " • Section " + data.student.section;
    } else {
      idLineEl.textContent = "";
      nameEl.textContent = "";
      yearEl.textContent = "";
    }
    msgEl.textContent = data.message || "";
    if (typeof data.entered_count === "number" && enteredCountEl) {
      enteredCountEl.textContent = String(data.entered_count);
    }
    if (nextBtn) nextBtn.style.display = "inline-flex";
  }

  function showNetworkError() {
    showResult({
      result: "NETWORK",
      title: "NOT VERIFIED",
      message: "Network is down or timed out. NEVER allow entry on offline error — retry when connected.",
      student: null,
    });
  }

  async function postJson(url, body) {
    if (!navigator.onLine) {
      showNetworkError();
      return;
    }
    busy = true;
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 8000);
      const res = await fetch(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfToken,
        },
        body: JSON.stringify(body),
        signal: controller.signal,
      });
      clearTimeout(timer);
      if (res.status === 401 || res.status === 403) {
        showResult({
          result: "NETWORK",
          title: "SESSION EXPIRED",
          message: "Please log in again before scanning.",
          student: null,
        });
        return;
      }
      const data = await res.json();
      showResult(data);
    } catch (err) {
      showNetworkError();
    } finally {
      busy = false;
    }
  }

  function onScanSuccess(decodedText) {
    const now = Date.now();
    // Ignore duplicate frames for the same code within 3 seconds
    if (busy || (decodedText === lastToken && now - lastTime < 3000)) return;
    lastToken = decodedText;
    lastTime = now;
    if (scanner) {
      try { scanner.pause(true); } catch (e) {}
    }
    postJson("/api/gate/scan", { qr_token: decodedText });
  }

  if (startBtn) {
    startBtn.addEventListener("click", async function () {
      if (typeof Html5Qrcode === "undefined") {
        showResult({
          result: "INVALID",
          title: "SCANNER UNAVAILABLE",
          message: "Camera library did not load. Use the Student ID fallback below.",
        });
        return;
      }
      startBtn.disabled = true;
      startBtn.textContent = "Camera running...";
      scanner = new Html5Qrcode("reader");
      try {
        await scanner.start(
          { facingMode: "environment" },
          { fps: 10, qrbox: { width: 240, height: 240 } },
          onScanSuccess,
          function () {} // ignore per-frame decode misses
        );
      } catch (err) {
        startBtn.disabled = false;
        startBtn.textContent = "Start Camera Scanner";
        showResult({
          result: "NETWORK",
          title: "CAMERA BLOCKED",
          message: "Allow camera permission (HTTPS required on phones) or use Student ID fallback below.",
        });
      }
    });
  }

  if (nextBtn) {
    nextBtn.addEventListener("click", function () {
      resultBox.className = "gate-result";
      nextBtn.style.display = "none";
      lastToken = "";
      if (scanner) {
        try { scanner.resume(); } catch (e) {}
      }
    });
  }

  if (lookupForm) {
    lookupForm.addEventListener("submit", function (e) {
      e.preventDefault();
      const sid = (lookupInput.value || "").trim().toUpperCase();
      if (!sid) return;
      postJson("/api/gate/lookup", { student_id: sid, reason: "Dead phone / unreadable QR" });
    });
  }
})();
