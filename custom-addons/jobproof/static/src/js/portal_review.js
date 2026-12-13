/** @odoo-module **/
import publicWidget from "@web/legacy/js/public/public_widget";

publicWidget.registry.JobproofReviewDocument = publicWidget.Widget.extend({
    selector: "#jp_review_modal",

    start() {
        const el = this.el;
        this.frame = el.querySelector(".jp_review_frame");
        this.loader = el.querySelector(".jp_review_loader");
        this.url = el.dataset.jpReviewUrl;

        // Native listeners: iframe "load" does not bubble, so widget `events` can't catch it.
        this.frame.addEventListener("load", () => {
            if (this.frame.getAttribute("src")) {
                this.loader.classList.add("d-none");
            }
        });
        el.addEventListener("show.bs.modal", () => {
            this.loader.classList.remove("d-none");
            // Fresh render each time; the server builds it from the saved draft.
            const src = `${this.url}&_t=${Date.now()}`;
            this.frame.setAttribute("src", src);
            const link = el.querySelector(".jp_review_newtab");
            if (link) { link.href = this.url; }
        });
        el.addEventListener("hidden.bs.modal", () => {
            this.frame.removeAttribute("src");
        });

        if (el.dataset.jpAutoOpen) {
            const ModalClass = window.Modal || (window.bootstrap && window.bootstrap.Modal);
            if (ModalClass) {
                ModalClass.getOrCreateInstance(el).show();
            } else {
                $(el).modal("show");
            }
        }
        return this._super(...arguments);
    },
});