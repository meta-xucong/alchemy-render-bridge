(css, alchemyUrl, providerUrl) => {
    if (window !== window.top || location.pathname !== "/" || location.hostname !== "127.0.0.1")
        return;
    const page = location.href === alchemyUrl ? "alchemy" : location.href === providerUrl ? "provider" : null;
    if (!page) return;

    document.addEventListener("DOMContentLoaded", () => {
        const byId = (id) => document.getElementById(id);
        const header = document.querySelector("body > header");
        const nodePage = Boolean(byId("current") && byId("node"));
        if (!header || (!nodePage && (page === "alchemy" || !byId("history-title")))) return;

        const style = document.createElement("style");
        style.textContent = css;
        document.head.append(style);
        const root = document.documentElement;
        root.dataset.renderbridge = nodePage ? "alchemy" : page;
        if (window.chrome?.webview) {
            root.dataset.rbCodexBlocked = "";
            window.chrome.webview.addEventListener("message", ({ data }) => {
                if (data === "rb-codex-ready") delete root.dataset.rbCodexBlocked;
                if (data === "rb-codex-blocked") root.dataset.rbCodexBlocked = "";
            });
        }
        if (nodePage) arrangeNode(header, byId, page === "alchemy" ? "Alchemy 节点" : "404token 节点");
    }, { once: true });

    function arrangeNode(header, byId, title) {
        const current = byId("current").closest("section");
        const account = byId("accountBinding")?.closest("section");
        const codex = byId("codexHealth")?.closest("section");
        const metrics = byId("total")?.closest("section");
        const history = byId("recent")?.closest("section");
        const node = byId("node");
        const updated = byId("updated");
        const tracking = byId("tracking");
        const heading = header.querySelector("h1");
        if (!node || !heading) return;

        heading.textContent = title;
        if (updated) header.querySelector(".row")?.append(updated);
        if (tracking && metrics) metrics.append(tracking);

        const status = document.createElement("div");
        status.className = "rb-node-status";
        const stateBadge = document.createElement("span");
        stateBadge.className = "rb-badge";
        const heartbeat = document.createElement("span");
        heartbeat.className = "muted";
        status.append(stateBadge, heartbeat);
        current.querySelector("h2").after(status);
        byId("current").setAttribute("aria-live", "polite");

        const detail = document.createElement("details");
        detail.className = "rb-node-details";
        const summary = document.createElement("summary");
        summary.textContent = "节点标识";
        detail.append(summary, node);
        current.append(detail);

        const sync = () => {
            const parts = node.textContent.trim().split(" · ").map((part) => part.trim());
            const state = parts.length >= 3 ? parts[2] : node.textContent.trim();
            const pulse = parts.find((part) => part.startsWith("心跳")) || "";
            stateBadge.textContent = state;
            stateBadge.dataset.tone = /离线|失败|不可用|已撤销|需要处理/.test(state) ? "warning" :
                /忙碌|执行中/.test(state) ? "active" : /空闲|在线|正常/.test(state) ? "ready" : "";
            heartbeat.textContent = pulse;
        };
        sync();
        new MutationObserver(sync).observe(node, { childList: true, characterData: true, subtree: true });

        const overview = document.createElement("div");
        overview.className = "rb-overview";
        current.before(overview);
        overview.append(current);
        const side = account || codex;
        if (side) {
            side.classList.add("rb-node-side");
            if (account) {
                const accountHeading = account.querySelector("h2");
                if (accountHeading) accountHeading.textContent = "Alchemy 账号绑定";
                if (codex) {
                    codex.classList.remove("card");
                    codex.classList.add("rb-codex-status");
                    const codexHeading = codex.querySelector("h2");
                    if (codexHeading) {
                        const subheading = document.createElement("h3");
                        subheading.textContent = codexHeading.textContent;
                        codexHeading.replaceWith(subheading);
                    }
                    account.append(codex);
                }
            }
            overview.append(side);
        }
        if (metrics && history) metrics.after(history);
    }
}
