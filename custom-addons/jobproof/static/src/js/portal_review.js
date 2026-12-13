/** @odoo-module **/
import publicWidget from "@web/legacy/js/public/public_widget";

publicWidget.registry.JobproofReviewDocument = publicWidget.Widget.extend({
    selector: "#jp_review_modal",

    start() {
        const res = this._super(...arguments);
        const el = this.el;
        this.frame = el.querySelector(".jp_review_frame");
        this.loader = el.querySelector(".jp_review_loader");
        this.url = el.dataset.jpReviewUrl;

        this.frame.addEventListener("load", () => {
            if (this.frame.getAttribute("src")) {
                this.loader.classList.add("d-none");
            }
        });

        el.addEventListener("show.bs.modal", () => {
            this.loader.classList.remove("d-none");
            const src = `${this.url}&_t=${Date.now()}#toolbar=0&navpanes=0&scrollbar=1&view=FitH`;
            this.frame.setAttribute("src", src);
            const link = el.querySelector(".jp_review_newtab");
            if (link) {
                link.href = this.url;
            }
        });

        el.addEventListener("hidden.bs.modal", () => {
            this.frame.removeAttribute("src");
        });

        if (el.dataset.jpAutoOpen) {
            setTimeout(() => {
                const ModalClass = window.Modal || (window.bootstrap && window.bootstrap.Modal);
                if (ModalClass) {
                    ModalClass.getOrCreateInstance(el).show();
                } else if (window.$) {
                    window.$(el).modal("show");
                }
            }, 50);
        }

        return res;
    },
});