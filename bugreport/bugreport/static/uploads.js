/* Keep report drafts in the form until a save succeeds. Do not store draft text in browser storage. */
(function () {
  "use strict";

  function status(form, message, error) {
    var el = form.querySelector("[data-br-status]");
    if (!el) {
      el = document.createElement("p");
      el.dataset.brStatus = "1";
      el.setAttribute("role", "status");
      form.appendChild(el);
    }
    el.className = error ? "br-banner br-banner-err" : "br-banner br-banner-ok";
    el.textContent = message;
  }

  function refreshFiles(form) {
    var card = form.closest("[data-report-id]");
    return fetch(window.location.pathname, { credentials: "same-origin" })
      .then(function (response) {
        if (!response.ok || response.redirected) throw new Error("listing unavailable");
        return response.text();
      })
      .then(function (html) {
        var page = new DOMParser().parseFromString(html, "text/html");
        var updated = page.querySelector('[data-report-id="' + card.dataset.reportId + '"] .br-files');
        if (!updated) throw new Error("listing unavailable");
        card.querySelector(".br-files").replaceWith(updated);
        wireUpload(updated.querySelector("[data-br-upload]"));
      });
  }

  function wireSubmit(form, handle) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (form.dataset.brBusy) return;
      if (handle) {
        form.querySelector("[data-br-body]").value = JSON.stringify(handle.getDoc());
        if (handle.hasPendingUploads && handle.hasPendingUploads()) {
          status(form, "Wait for the image upload to finish, then save the report.", true);
          return;
        }
      } else {
        var file = form.querySelector('[name="file"]').files[0];
        if (!file) {
          status(form, "Select a file to attach.", true);
          return;
        }
        if (file.size > Number(form.dataset.maxFileBytes)) {
          status(form, "File exceeds the " + form.dataset.maxFileBytes + " byte upload limit.", true);
          return;
        }
      }
      form.dataset.brBusy = "1";
      var button = form.querySelector('button[type="submit"]');
      if (button) button.disabled = true;
      status(form, handle ? "Saving report..." : "Uploading file...", false);
      var headers = { Accept: "application/json" };
      var csrf = form.querySelector('[name="csrf_token"]');
      if (csrf) headers["X-CSRFToken"] = csrf.value;
      var body = new FormData(form);
      if (!handle) {
        if (!form.brUploadId) form.brUploadId = window.LotekReportingEditor.newUploadId();
        body.append("upload_id", form.brUploadId);
      }
      fetch(form.action, {
        method: "POST", credentials: "same-origin", headers: headers, body: body
      }).then(function (response) {
        if (response.redirected) throw new Error("Session unavailable. Sign in, then retry. Your draft is unchanged.");
        return response.json().catch(function () {
          var messages = {
            400: "Request rejected. Check your input and session, then retry.",
            403: "You do not have permission to change this report.",
            404: "Report unavailable. Your draft is unchanged.",
            413: "File exceeds the upload limit.",
            503: "File storage is unavailable. Try again later."
          };
          throw new Error(messages[response.status] || "Request failed. Your draft is unchanged. Retry when connected.");
        }).then(function (data) {
          if (!response.ok || !data.ok) throw new Error(data.error || "Request failed. Your draft is unchanged.");
          if (handle) {
            window.location.assign(data.location);
          } else {
            delete form.brUploadId;
            form.querySelector('[name="file"]').value = "";
            status(form, "File attached.", false);
            return refreshFiles(form).catch(function () {
              status(form, "File attached. Save your draft, then reload to refresh the file list. Do not upload it again.", false);
            });
          }
        });
      }).catch(function (error) {
        status(form, error.message || "Request failed. Your draft is unchanged.", true);
      }).finally(function () {
        delete form.dataset.brBusy;
        if (button) button.disabled = false;
      });
    });
  }

  function wireUpload(form) {
    if (!form) return;
    form.querySelector('[name="file"]').addEventListener("change", function () {
      delete form.brUploadId;
    });
    wireSubmit(form, null);
  }

  document.querySelectorAll("[data-br-editor]").forEach(function (el) {
    if (el.dataset.brMounted) return;
    el.dataset.brMounted = "1";
    var handle = window.LotekReportingEditor.mount(el);
    var form = el.closest("form");
    if (!form) return;
    var body = form.querySelector("[data-br-body]");
    if (body) {
      body.style.display = "none";
      wireSubmit(form, handle);
    }
  });
  document.querySelectorAll("[data-br-upload]").forEach(wireUpload);
})();
