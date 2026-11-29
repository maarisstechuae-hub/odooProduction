/** @odoo-module **/

import { Component, onWillStart, onWillUnmount, useEffect, useRef, useState } from "@odoo/owl";
import { loadBundle } from "@web/core/assets";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

// A single navy (the JobProof app icon colour) and its tints. Workflow states
// darken as the work moves forward, so the darkest ink is always "done".
const NAVY = "#0c4a6e";
const NAVY_DARK = "#082f49";
const MUTED = "#64748b";
const GRID = "#eef2f5";
const STATE_COLORS = {
    cancelled: "#e2e8ee",
    draft: "#c5d3dc",
    assigned: "#9fb6c4",
    in_progress: "#6d92a8",
    rejected: "#475569",
    submitted: "#3d6e8b",
    to_approve: "#3d6e8b",
    approved: NAVY,
    done: NAVY,
};
const RESULT_COLORS = { pass: NAVY, fail: "#9fb6c4", na: "#dbe4e9" };
const PALETTE = [
    NAVY, "#3d6e8b", "#6d92a8", "#92aebe", "#b6c9d3",
    NAVY_DARK, "#2f5f7e", "#5a7f96", "#7f9fb3", "#c5d3dc",
];
const WORKLOAD_STATES = ["assigned", "in_progress", "rejected", "submitted", "approved"];

const CHECKLIST_TYPES = [
    { key: "", label: _t("All Checklists") },
    { key: "equipment", label: _t("Equipment Checklists") },
    { key: "operator", label: _t("Operator Checklists") },
];

const PERIODS = [
    { key: "month", label: _t("This Month") },
    { key: "quarter", label: _t("This Quarter") },
    { key: "year", label: _t("This Year") },
    { key: "all", label: _t("All Time") },
];

/** Writes the total in the hole of a doughnut. */
const centerTextPlugin = {
    id: "jpCenterText",
    afterDraw(chart, args, options) {
        if (!options || options.text === undefined) {
            return;
        }
        const { ctx, chartArea } = chart;
        const x = (chartArea.left + chartArea.right) / 2;
        const y = (chartArea.top + chartArea.bottom) / 2;
        ctx.save();
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillStyle = NAVY;
        ctx.font = "700 26px system-ui, -apple-system, 'Segoe UI', sans-serif";
        ctx.fillText(String(options.text), x, y - 8);
        ctx.fillStyle = MUTED;
        ctx.font = "500 12px system-ui, -apple-system, 'Segoe UI', sans-serif";
        ctx.fillText(options.label || "", x, y + 16);
        ctx.restore();
    },
};

function verticalGradient(context, from, to) {
    const { chart } = context;
    const area = chart.chartArea;
    if (!area) {
        return from;
    }
    const gradient = chart.ctx.createLinearGradient(0, area.bottom, 0, area.top);
    gradient.addColorStop(0, from);
    gradient.addColorStop(1, to);
    return gradient;
}

export class JobproofDashboard extends Component {
    static template = "jobproof.Dashboard";
    static props = ["*"];

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.periods = PERIODS;
        this.checklistTypes = CHECKLIST_TYPES;
        this.stateColors = STATE_COLORS;
        // Opened from "Equipment/Operator Checklist Dashboard", it starts on that kind.
        const context = (this.props.action && this.props.action.context) || {};
        this.state = useState({
            data: null,
            period: "all",
            loading: true,
            filters: {
                category_id: "", inspector_id: "", state: "", date_from: "", date_to: "",
                checklist_type: context.jobproof_checklist_type || "",
            },
        });
        this.charts = [];
        this.canvases = {
            trend: useRef("trend"),
            taskStates: useRef("taskStates"),
            results: useRef("results"),
            jobStates: useRef("jobStates"),
            categories: useRef("categories"),
            inspectors: useRef("inspectors"),
            customers: useRef("customers"),
        };

        onWillStart(async () => {
            await loadBundle("web.chartjs_lib");
            await this.load();
        });
        useEffect(
            () => {
                this.renderCharts();
                return () => this.destroyCharts();
            },
            () => [this.state.data]
        );
        onWillUnmount(() => this.destroyCharts());
    }

    async load() {
        this.state.loading = true;
        try {
            this.state.data = await this.orm.call(
                "jobproof.dashboard", "get_dashboard_data", [], {
                    period: this.state.period,
                    filters: { ...this.state.filters },
                }
            );
        } finally {
            this.state.loading = false;
        }
    }

    async setPeriod(period) {
        // A preset period replaces any custom date range.
        this.state.filters.date_from = "";
        this.state.filters.date_to = "";
        this.state.period = period;
        await this.load();
    }

    async setFilter(key, value) {
        this.state.filters[key] = value;
        await this.load();
    }

    async clearFilters() {
        Object.assign(this.state.filters, { category_id: "", inspector_id: "", state: "", date_from: "", date_to: "" });
        // The checklist kind is a tab, not a filter: clearing keeps it.
        await this.load();
    }

    get hasFilters() {
        const { checklist_type, ...rest } = this.state.filters;
        return Object.values(rest).some(Boolean);
    }

    get dashboardTitle() {
        const kind = this.state.filters.checklist_type;
        if (kind === "equipment") {
            return _t("Equipment Checklist Dashboard");
        }
        if (kind === "operator") {
            return _t("Operator Checklist Dashboard");
        }
        return _t("Dashboard");
    }

    async setChecklistType(kind) {
        await this.setFilter("checklist_type", kind);
    }

    openType(row, which) {
        const domain = [["checklist_type", "=", row.key]];
        if (which === "open") {
            domain.push(["state", "in", ["assigned", "in_progress", "rejected"]]);
        } else if (which === "awaiting") {
            domain.push(["state", "=", "submitted"]);
        } else if (which === "approved") {
            domain.push(["state", "=", "approved"]);
        } else if (which === "failed") {
            domain.push(["state", "=", "approved"], ["result", "=", "fail"]);
        } else {
            domain.push(["state", "!=", "cancelled"]);
        }
        this.openList("jobproof.task", domain, row.label);
    }

    get customRange() {
        return Boolean(this.state.filters.date_from || this.state.filters.date_to);
    }

    reviewTask(row) {
        this.openRecord("jobproof.task", row.id);
    }

    get greeting() {
        const hour = new Date().getHours();
        if (hour < 12) {
            return _t("Good morning");
        }
        return hour < 17 ? _t("Good afternoon") : _t("Good evening");
    }

    get periodLabel() {
        if (this.customRange) {
            const { date_from, date_to } = this.state.filters;
            return `${date_from || "…"} → ${date_to || "…"}`;
        }
        return PERIODS.find((p) => p.key === this.state.period).label;
    }

    formatNumber(value) {
        return (value || 0).toLocaleString();
    }

    stateBadgeStyle(state) {
        const color = STATE_COLORS[state] || MUTED;
        return `background:${color}33;border-color:${color}`;
    }

    // ------------------------------------------------------------------
    // Navigation
    // ------------------------------------------------------------------
    openList(model, domain, name) {
        this.action.doAction({
            type: "ir.actions.act_window",
            name,
            res_model: model,
            domain,
            views: [
                [false, "list"],
                [false, "form"],
            ],
            target: "current",
        });
    }

    statusLabel(status) {
        return {
            overdue: _t("Overdue"),
            inspecting: _t("Inspecting"),
            today: _t("Due today"),
            assigned: _t("Assigned"),
            free: _t("Free"),
        }[status];
    }

    formatDateTime(value) {
        // Server datetimes are UTC "YYYY-MM-DD HH:MM:SS"; show them locally.
        const date = new Date(value.replace(" ", "T") + "Z");
        return date.toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
    }

    openInspector(row) {
        this.openList(
            "jobproof.task",
            [["inspector_id", "=", row.id], ["state", "not in", ["cancelled", "draft"]]],
            row.name
        );
    }

    openRecord(model, id) {
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: model,
            res_id: id,
            views: [[false, "form"]],
            target: "current",
        });
    }

    openKpi(kpi) {
        this.openList(kpi.model, kpi.domain, kpi.label);
    }

    // ------------------------------------------------------------------
    // Charts
    // ------------------------------------------------------------------
    destroyCharts() {
        for (const chart of this.charts) {
            chart.destroy();
        }
        this.charts = [];
    }

    makeChart(refName, config) {
        const canvas = this.canvases[refName].el;
        if (!canvas) {
            return;
        }
        config.options = Object.assign(
            { responsive: true, maintainAspectRatio: false },
            config.options || {}
        );
        this.charts.push(new Chart(canvas, config));
    }

    /** Shared click handler: a slice or bar opens the records behind it. */
    sliceClick(model, items, title) {
        return (event, elements) => {
            if (elements.length) {
                const item = items[elements[0].index];
                this.openList(model, item.domain, `${title}: ${item.label}`);
            }
        };
    }

    renderCharts() {
        const data = this.state.data;
        if (!data) {
            return;
        }
        Chart.defaults.font.family = "system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif";
        Chart.defaults.color = MUTED;
        const legendBottom = {
            position: "bottom",
            labels: { usePointStyle: true, pointStyle: "rectRounded", boxWidth: 8, boxHeight: 8, padding: 14 },
        };
        const tooltip = {
            backgroundColor: NAVY_DARK,
            padding: 10,
            cornerRadius: 6,
            titleFont: { weight: "700" },
        };

        // Twelve-month activity: jobs as bars, workflow as lines.
        this.makeChart("trend", {
            type: "bar",
            data: {
                labels: data.trend.labels,
                datasets: [
                    {
                        label: _t("Jobs"),
                        data: data.trend.jobs,
                        backgroundColor: "#d5e0e7",
                        hoverBackgroundColor: "#b6c9d3",
                        borderRadius: 3,
                        maxBarThickness: 34,
                        order: 3,
                    },
                    {
                        type: "line",
                        label: _t("Submitted"),
                        data: data.trend.submitted,
                        borderColor: "#6d92a8",
                        backgroundColor: "#6d92a8",
                        borderDash: [5, 4],
                        tension: 0.35,
                        borderWidth: 2,
                        pointRadius: 3,
                        pointHoverRadius: 7,
                        order: 2,
                    },
                    {
                        type: "line",
                        label: _t("Approved"),
                        data: data.trend.approved,
                        borderColor: NAVY,
                        backgroundColor: (ctx) =>
                            verticalGradient(ctx, "rgba(12,74,110,0)", "rgba(12,74,110,0.12)"),
                        fill: true,
                        tension: 0.35,
                        borderWidth: 2.5,
                        pointRadius: 3,
                        pointBackgroundColor: NAVY,
                        pointHoverRadius: 7,
                        order: 1,
                    },
                ],
            },
            options: {
                interaction: { mode: "index", intersect: false },
                plugins: { legend: legendBottom, tooltip },
                scales: {
                    x: { grid: { display: false } },
                    y: { beginAtZero: true, ticks: { precision: 0 }, grid: { color: GRID }, border: { display: false } },
                },
            },
        });

        const doughnut = (refName, items, colors, model, title, centerLabel) => {
            const total = items.reduce((sum, i) => sum + i.count, 0);
            this.makeChart(refName, {
                type: "doughnut",
                data: {
                    labels: items.map((i) => i.label),
                    datasets: [
                        {
                            data: items.map((i) => i.count),
                            backgroundColor: items.map((i, idx) => colors[i.key] || PALETTE[idx % PALETTE.length]),
                            borderColor: "#ffffff",
                            borderWidth: 2,
                            hoverOffset: 6,
                        },
                    ],
                },
                options: {
                    cutout: "72%",
                    onClick: this.sliceClick(model, items, title),
                    plugins: {
                        legend: legendBottom,
                        tooltip,
                        jpCenterText: { text: total.toLocaleString(), label: centerLabel },
                    },
                },
                plugins: [centerTextPlugin],
            });
        };
        doughnut("taskStates", data.task_states, STATE_COLORS, "jobproof.task", _t("Inspections"), _t("inspections"));
        doughnut("jobStates", data.job_states, STATE_COLORS, "jobproof.job", _t("Jobs"), _t("jobs"));

        this.makeChart("results", {
            type: "pie",
            data: {
                labels: data.results.map((r) => r.label),
                datasets: [
                    {
                        data: data.results.map((r) => r.count),
                        backgroundColor: data.results.map((r) => RESULT_COLORS[r.key]),
                        borderColor: "#ffffff",
                        borderWidth: 2,
                        hoverOffset: 6,
                    },
                ],
            },
            options: {
                onClick: this.sliceClick("jobproof.task", data.results, _t("Results")),
                plugins: { legend: legendBottom, tooltip },
            },
        });

        const categories = data.categories.map((c) => ({
            ...c,
            label: c.name,
            domain: [
                ["equipment_id.category_id", "=", c.id],
                ["state", "!=", "cancelled"],
            ],
        }));
        this.makeChart("categories", {
            type: "polarArea",
            data: {
                labels: categories.map((c) => c.label),
                datasets: [
                    {
                        data: categories.map((c) => c.count),
                        backgroundColor: categories.map((c, idx) => PALETTE[idx % PALETTE.length] + "d9"),
                        borderColor: "#ffffff",
                        borderWidth: 2,
                    },
                ],
            },
            options: {
                onClick: this.sliceClick("jobproof.task", categories, _t("Equipment type")),
                scales: { r: { ticks: { display: false }, grid: { color: GRID } } },
                plugins: { legend: legendBottom, tooltip },
            },
        });

        // Who is carrying what, stacked by where each inspection stands.
        const stateLabels = Object.fromEntries(
            data.task_states.map((s) => [s.key, s.label])
        );
        this.makeChart("inspectors", {
            type: "bar",
            data: {
                labels: data.inspectors.map((i) => i.name),
                datasets: WORKLOAD_STATES.map((state) => ({
                    label: stateLabels[state] || state,
                    data: data.inspectors.map((i) => i[state] || 0),
                    backgroundColor: STATE_COLORS[state],
                    borderColor: "#ffffff",
                    borderWidth: { right: 1 },
                    borderSkipped: false,
                    maxBarThickness: 22,
                })),
            },
            options: {
                indexAxis: "y",
                onClick: (event, elements) => {
                    if (elements.length) {
                        const inspector = data.inspectors[elements[0].index];
                        const state = WORKLOAD_STATES[elements[0].datasetIndex];
                        this.openList(
                            "jobproof.task",
                            [
                                ["inspector_id", "=", inspector.id],
                                ["state", "=", state],
                            ],
                            inspector.name
                        );
                    }
                },
                plugins: { legend: legendBottom, tooltip },
                scales: {
                    x: { stacked: true, beginAtZero: true, ticks: { precision: 0 }, grid: { color: GRID }, border: { display: false } },
                    y: { stacked: true, grid: { display: false } },
                },
            },
        });

        this.makeChart("customers", {
            type: "bar",
            data: {
                labels: data.customers.map((c) => c.name),
                datasets: [
                    {
                        label: _t("Jobs"),
                        data: data.customers.map((c) => c.count),
                        backgroundColor: NAVY,
                        hoverBackgroundColor: NAVY_DARK,
                        borderRadius: 3,
                        maxBarThickness: 32,
                    },
                ],
            },
            options: {
                onClick: (event, elements) => {
                    if (elements.length) {
                        const customer = data.customers[elements[0].index];
                        this.openList("jobproof.job", [["partner_id", "=", customer.id]], customer.name);
                    }
                },
                plugins: { legend: { display: false }, tooltip },
                scales: {
                    x: { grid: { display: false }, ticks: { autoSkip: false, maxRotation: 40 } },
                    y: { beginAtZero: true, ticks: { precision: 0 }, grid: { color: GRID }, border: { display: false } },
                },
            },
        });
    }
}

registry.category("actions").add("jobproof_dashboard", JobproofDashboard);
