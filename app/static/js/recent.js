document.addEventListener("DOMContentLoaded", () => {
    const section = document.getElementById("recentlyViewedSection");
    const grid = document.getElementById("recentlyViewedGrid");
    const body = document.getElementById("recentlyViewedBody");
    const toggleBtn = document.getElementById("recentToggleBtn");
    const leftBtn = document.getElementById("recentScrollLeft");
    const rightBtn = document.getElementById("recentScrollRight");
    if (!section || !grid) return;

    let items = [];
    try {
        items = JSON.parse(localStorage.getItem("maxcinema_recently_viewed") || "[]");
    } catch (err) {
        items = [];
    }

    if (!Array.isArray(items) || items.length === 0) return;

    const safeHref = (url) => {
        const s = String(url || "#");
        return s.startsWith("/") || s.startsWith("http://") || s.startsWith("https://") ? s : "#";
    };

    const maxItems = 8;
    const visible = items.slice(0, maxItems);
    grid.textContent = "";
    visible.forEach((item) => {
        const title = String(item.title || "Untitled");
        const type = String(item.type || "").toUpperCase();
        const year = item.year != null ? String(item.year) : "";
        const image = String(item.image || "");

        const link = document.createElement("a");
        link.href = safeHref(item.url);
        link.className = "group block flex-none bg-white rounded-md overflow-hidden shadow-sm hover:shadow-md transition-all border border-gray-100";
        link.style.width = "86px";

        const imgWrap = document.createElement("div");
        imgWrap.className = "relative bg-gray-100";
        imgWrap.style.height = "118px";

        const img = document.createElement("img");
        img.src = image;
        img.alt = title;
        img.className = "w-full h-full object-cover transition-transform duration-500 group-hover:scale-105";
        img.loading = "lazy";
        imgWrap.appendChild(img);

        if (type) {
            const badge = document.createElement("span");
            badge.style.cssText = "position:absolute;top:4px;right:4px;font-size:8px;font-weight:900;text-transform:uppercase;background:rgba(0,0,0,.75);color:#fff;padding:1px 6px;border-radius:4px;";
            badge.textContent = type;
            imgWrap.appendChild(badge);
        }

        const meta = document.createElement("div");
        meta.style.padding = "6px";

        const yearRow = document.createElement("div");
        yearRow.className = "flex items-center justify-end";
        yearRow.style.marginBottom = "2px";
        const yearSpan = document.createElement("span");
        yearSpan.style.cssText = "font-size:9px;color:#6b7280;font-weight:700;";
        yearSpan.textContent = year;
        yearRow.appendChild(yearSpan);

        const titleP = document.createElement("p");
        titleP.style.cssText = "font-size:11px;font-weight:700;color:#111827;line-height:1.2;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;";
        titleP.textContent = title;

        meta.appendChild(yearRow);
        meta.appendChild(titleP);
        link.appendChild(imgWrap);
        link.appendChild(meta);
        grid.appendChild(link);
    });

    section.classList.remove("hidden");

    const collapsedKey = "maxcinema_recent_collapsed";
    const applyCollapsedState = (collapsed) => {
        if (!body || !toggleBtn) return;
        body.classList.toggle("hidden", collapsed);
        toggleBtn.textContent = collapsed ? "Show" : "Hide";
    };

    if (toggleBtn && body) {
        const isCollapsed = localStorage.getItem(collapsedKey) === "1";
        applyCollapsedState(isCollapsed);
        toggleBtn.addEventListener("click", () => {
            const current = localStorage.getItem(collapsedKey) === "1";
            const next = !current;
            localStorage.setItem(collapsedKey, next ? "1" : "0");
            applyCollapsedState(next);
        });
    }

    if (leftBtn && rightBtn) {
        const scrollAmount = () => Math.max(220, Math.floor(grid.clientWidth * 0.7));
        const refreshButtons = () => {
            const maxLeft = Math.max(0, grid.scrollWidth - grid.clientWidth);
            const atStart = grid.scrollLeft <= 2;
            const atEnd = grid.scrollLeft >= (maxLeft - 2);
            leftBtn.disabled = atStart;
            rightBtn.disabled = atEnd;
            leftBtn.classList.toggle("opacity-40", atStart);
            rightBtn.classList.toggle("opacity-40", atEnd);
        };
        leftBtn.addEventListener("click", () => {
            grid.scrollBy({ left: -scrollAmount(), behavior: "smooth" });
        });
        rightBtn.addEventListener("click", () => {
            grid.scrollBy({ left: scrollAmount(), behavior: "smooth" });
        });
        grid.addEventListener("scroll", refreshButtons, { passive: true });
        window.addEventListener("resize", refreshButtons);
        refreshButtons();
    }
});
