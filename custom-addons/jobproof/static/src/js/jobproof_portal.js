/** @odoo-module ignore */
/* SiteProof inspector workspace: signature pads, photos and the submit check.
 * Plain DOM script: the workspace pages are server rendered, and this only
 * adds what a form post cannot do on its own. */
(function () {
    "use strict";

    const MAX_PHOTO_SIDE = 1600;

    function initSignaturePad(pad) {
        const canvas = pad.querySelector("canvas");
        const input = pad.querySelector("input[type=hidden]");
        const ctx = canvas.getContext("2d");
        let drawing = false;
        let dirty = false;

        function resize() {
            const ratio = window.devicePixelRatio || 1;
            const rect = canvas.getBoundingClientRect();
            canvas.width = rect.width * ratio;
            canvas.height = rect.height * ratio;
            ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
            ctx.lineWidth = 2.2;
            ctx.lineCap = "round";
            ctx.lineJoin = "round";
            ctx.strokeStyle = "#14304f";
        }
        function point(event) {
            const rect = canvas.getBoundingClientRect();
            return { x: event.clientX - rect.left, y: event.clientY - rect.top };
        }
        canvas.addEventListener("pointerdown", (event) => {
            drawing = true;
            canvas.setPointerCapture(event.pointerId);
            const p = point(event);
            ctx.beginPath();
            ctx.moveTo(p.x, p.y);
        });
        canvas.addEventListener("pointermove", (event) => {
            if (!drawing) {
                return;
            }
            const p = point(event);
            ctx.lineTo(p.x, p.y);
            ctx.stroke();
            dirty = true;
        });
        const stop = () => {
            if (drawing && dirty) {
                input.value = canvas.toDataURL("image/png");
            }
            drawing = false;
        };
        canvas.addEventListener("pointerup", stop);
        canvas.addEventListener("pointercancel", stop);
        pad.querySelector("[data-jp-clear]").addEventListener("click", () => {
            ctx.clearRect(0, 0, canvas.width, canvas.height);
            input.value = "";
            dirty = false;
        });
        resize();
    }

    function initPhoto(box) {
        const fileInput = box.querySelector("input[type=file]");
        const hidden = box.querySelector("input[type=hidden]");
        const img = box.querySelector("img");
        fileInput.addEventListener("change", () => {
            const file = fileInput.files && fileInput.files[0];
            if (!file) {
                return;
            }
            const reader = new FileReader();
            reader.onload = () => {
                const source = new Image();
                source.onload = () => {
                    // Shrink before posting: a 12 MP phone photo is evidence,
                    // not a print, and it has to fit in one form post.
                    const scale = Math.min(1, MAX_PHOTO_SIDE / Math.max(source.width, source.height));
                    const canvas = document.createElement("canvas");
                    canvas.width = Math.round(source.width * scale);
                    canvas.height = Math.round(source.height * scale);
                    canvas.getContext("2d").drawImage(source, 0, 0, canvas.width, canvas.height);
                    hidden.value = canvas.toDataURL("image/jpeg", 0.8);
                    img.src = hidden.value;
                    img.classList.remove("d-none");
                    box.dataset.jpHas = "1";
                };
                source.src = reader.result;
            };
            reader.readAsDataURL(file);
        });
    }

    function initFile(box) {
        const input = box.querySelector("input[type=file]");
        const label = box.querySelector("[data-jp-filename]");
        input.addEventListener("change", () => {
            const file = input.files && input.files[0];
            if (!file) {
                return;
            }
            if (file.size > 20 * 1024 * 1024) {
                window.alert("That file is larger than 20 MB. Choose a smaller one.");
                input.value = "";
                return;
            }
            label.textContent = "Selected: " + file.name + " (saved when you save the draft)";
            box.dataset.jpHas = "1";
        });
    }

    function isAnswered(question) {
        const type = question.dataset.jpRequired;
        if (type === "pass_fail") {
            return !!question.querySelector("input[type=radio]:checked");
        }
        if (type === "yesno" || type === "select") {
            if (question.querySelector("input[type=radio]")) {
                return !!question.querySelector("input[type=radio]:checked");
            }
        }
        if (type === "attachment") {
            return question.querySelector("[data-jp-file]").dataset.jpHas === "1";
        }
        if (type === "photo") {
            return question.querySelector("[data-jp-photo]").dataset.jpHas === "1";
        }
        if (type === "signature") {
            return !!question.querySelector("img") || !!question.querySelector("input[type=hidden]").value;
        }
        const field = question.querySelector("input.o_jp_ws_input:not(.o_jp_ws_remark), select, textarea");
        return !field || field.value.trim() !== "";
    }

    function initChecklist(form) {
        let submitting = false;
        form.querySelectorAll("[data-jp-submit]").forEach((button) => {
            button.addEventListener("click", () => {
                submitting = true;
            });
        });
        form.querySelectorAll("button[name=save_draft]").forEach((button) => {
            button.addEventListener("click", () => {
                submitting = false;
            });
        });
         form.querySelectorAll("button[name=review_document]").forEach((button) => {
            button.addEventListener("click", () => {
                submitting = false;
            });
        });
        form.addEventListener("submit", (event) => {
            form.querySelectorAll(".o_jp_ws_q--missing").forEach((q) => q.classList.remove("o_jp_ws_q--missing"));
            if (!submitting) {
                return;
            }
            const missing = [...form.querySelectorAll("[data-jp-required]")].filter((q) => !isAnswered(q));
            if (missing.length) {
                event.preventDefault();
                missing.forEach((q) => q.classList.add("o_jp_ws_q--missing"));
                missing[0].scrollIntoView({ behavior: "smooth", block: "center" });
                window.alert(
                    `Incomplete form: ${missing.length} required field(s) are still empty. ` +
                        "Fill them in, or save a draft and come back."
                );
            }
        });
    }

    // Jobs calendar: after a day is picked, bring that day's jobs into view
    // (as the phone app does) - but only when they start below the fold, so a
    // big screen keeps the calendar where it is.
    function revealDayList() {
        const list = document.getElementById("jp-day-list");
        const params = new URLSearchParams(window.location.search);
        if (!list || !params.has("day") || params.has("month")) {
            return;
        }
        if (list.getBoundingClientRect().top > window.innerHeight - 120) {
            list.scrollIntoView({ behavior: "smooth", block: "start" });
        }
    }

    function start() {
        revealDayList();
        document.querySelectorAll("[data-jp-signature]").forEach(initSignaturePad);
        document.querySelectorAll("[data-jp-photo]").forEach(initPhoto);
        document.querySelectorAll("[data-jp-file]").forEach(initFile);
        document.querySelectorAll("form[data-jp-checklist]").forEach(initChecklist);
        document.querySelectorAll("form[data-jp-confirm]").forEach((form) => {
            form.addEventListener("submit", (event) => {
                if (!window.confirm(form.dataset.jpConfirm)) {
                    event.preventDefault();
                }
            });
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", start);
    } else {
        start();
    }
})();
