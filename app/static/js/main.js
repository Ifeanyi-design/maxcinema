// MaxCinema public UI interactions: theme toggle, accessible nav, search, carousel, star ratings
(function () {
    const THEME_KEY = "maxcinema-theme";
    const darkMedia = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

    function getSystemTheme() {
        return darkMedia && darkMedia.matches ? "dark" : "light";
    }

    function getStoredTheme() {
        try {
            const v = localStorage.getItem(THEME_KEY);
            return v === "dark" || v === "light" ? v : null;
        } catch (e) {
            return null;
        }
    }

    function applyTheme(stored) {
        const effective = stored || getSystemTheme();
        const isDark = effective === "dark";
        document.documentElement.classList.toggle("dark", isDark);
        const meta = document.querySelector('meta[name="color-scheme"]');
        if (meta) {
            meta.setAttribute("content", stored || "light dark");
        }
        document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
            btn.setAttribute("aria-pressed", String(isDark));
            const nextLabel = isDark ? "Switch to light mode" : "Switch to dark mode";
            btn.setAttribute("aria-label", nextLabel);
            btn.setAttribute("title", nextLabel);
            const sr = btn.querySelector("[data-theme-toggle-label]");
            if (sr) sr.textContent = nextLabel;
        });
    }

    function toggleTheme() {
        const currentlyDark = document.documentElement.classList.contains("dark");
        const target = currentlyDark ? "light" : "dark";
        const systemTheme = getSystemTheme();
        try {
            if (target === systemTheme) {
                localStorage.removeItem(THEME_KEY);
                applyTheme(null);
                return;
            }
            localStorage.setItem(THEME_KEY, target);
        } catch (e) {
            // Apply in-memory even if storage is blocked
        }
        applyTheme(target);
    }

    // Initialize accessible toggle state
    applyTheme(getStoredTheme());

    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
        btn.addEventListener("click", toggleTheme);
    });

    // Follow OS changes only when user has not pinned an explicit override
    if (darkMedia && typeof darkMedia.addEventListener === "function") {
        darkMedia.addEventListener("change", () => {
            if (!getStoredTheme()) {
                applyTheme(null);
            }
        });
    }

    // Keep open tabs synchronized
    window.addEventListener("storage", (e) => {
        if (e.key === THEME_KEY) {
            applyTheme(getStoredTheme());
        }
    });

    // Header height helper
    function updateHeaderHeight() {
        const header = document.getElementById("header");
        if (header) {
            document.documentElement.style.setProperty("--header-height", header.offsetHeight + "px");
        }
    }

    // Dismissible seasonal ribbon + gentle snowfall overlay
    const holidayClose = document.getElementById("holiday-ribbon-close");
    const holidayRibbon = document.getElementById("holiday-ribbon");
    if (holidayClose && holidayRibbon) {
        holidayClose.addEventListener("click", () => {
            holidayRibbon.style.display = "none";
            try {
                sessionStorage.setItem("maxcinema_holiday_dismissed", "1");
            } catch (e) {}
            updateHeaderHeight();
        });
    }

    const snowCanvas = document.getElementById("holidaySnowCanvas");
    const snowToggleBtn = document.getElementById("holiday-snow-toggle");
    if (snowCanvas) {
        const SNOW_KEY = "maxcinema-snow-off";
        const prefersReducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        let snowDisabled = prefersReducedMotion;
        try {
            if (localStorage.getItem(SNOW_KEY) === "1") snowDisabled = true;
        } catch (e) {}

        let animId = null;
        let flakes = [];
        const ctx = snowCanvas.getContext ? snowCanvas.getContext("2d") : null;

        function syncSnowToggleUi() {
            document.documentElement.classList.toggle("holiday-snow-off", snowDisabled);
            if (snowToggleBtn) {
                snowToggleBtn.setAttribute("aria-pressed", String(!snowDisabled));
                const lbl = snowToggleBtn.querySelector("[data-snow-label]");
                if (lbl) lbl.textContent = snowDisabled ? "Snow Off" : "Snow";
            }
        }

        function resizeSnow() {
            if (!snowCanvas) return;
            snowCanvas.width = window.innerWidth;
            snowCanvas.height = window.innerHeight;
            const targetCount = Math.min(48, Math.max(22, Math.floor(window.innerWidth / 34)));
            flakes = Array.from({ length: targetCount }, () => ({
                x: Math.random() * snowCanvas.width,
                y: Math.random() * snowCanvas.height,
                r: 1.4 + Math.random() * 2.6,
                vy: 0.45 + Math.random() * 0.9,
                vx: (Math.random() - 0.5) * 0.4,
                wobble: Math.random() * Math.PI * 2,
                opacity: 0.4 + Math.random() * 0.5,
            }));
        }

        function drawSnow() {
            if (snowDisabled || document.hidden || !ctx) {
                animId = null;
                return;
            }
            const isDark = document.documentElement.classList.contains("dark");
            ctx.clearRect(0, 0, snowCanvas.width, snowCanvas.height);
            for (let i = 0; i < flakes.length; i++) {
                const f = flakes[i];
                f.wobble += 0.015;
                f.x += f.vx + Math.sin(f.wobble) * 0.35;
                f.y += f.vy;
                if (f.y > snowCanvas.height + 6) {
                    f.y = -6;
                    f.x = Math.random() * snowCanvas.width;
                }
                if (f.x > snowCanvas.width + 6) f.x = -6;
                if (f.x < -6) f.x = snowCanvas.width + 6;

                ctx.beginPath();
                ctx.arc(f.x, f.y, f.r, 0, Math.PI * 2);
                ctx.fillStyle = isDark
                    ? `rgba(255, 255, 255, ${f.opacity.toFixed(2)})`
                    : `rgba(186, 230, 253, ${Math.min(0.85, f.opacity + 0.15).toFixed(2)})`;
                ctx.fill();
            }
            animId = window.requestAnimationFrame(drawSnow);
        }

        function startSnow() {
            if (snowDisabled || !ctx || animId !== null) return;
            if (!flakes.length) resizeSnow();
            animId = window.requestAnimationFrame(drawSnow);
        }

        function stopSnow() {
            if (animId !== null) {
                window.cancelAnimationFrame(animId);
                animId = null;
            }
            if (ctx) ctx.clearRect(0, 0, snowCanvas.width, snowCanvas.height);
        }

        syncSnowToggleUi();
        if (!snowDisabled) {
            resizeSnow();
            startSnow();
        }

        window.addEventListener("resize", () => {
            if (!snowDisabled) resizeSnow();
        });
        document.addEventListener("visibilitychange", () => {
            if (document.hidden) stopSnow();
            else startSnow();
        });
        if (snowToggleBtn) {
            snowToggleBtn.addEventListener("click", () => {
                snowDisabled = !snowDisabled;
                try {
                    if (snowDisabled) localStorage.setItem(SNOW_KEY, "1");
                    else localStorage.removeItem(SNOW_KEY);
                } catch (e) {}
                syncSnowToggleUi();
                if (snowDisabled) stopSnow();
                else {
                    resizeSnow();
                    startSnow();
                }
            });
        }
    }

    // Accessible Genres dropdown (click + Escape + outside click + fine-pointer hover preview)
    const gerneBtn = document.getElementById("gerneBtn");
    const gerneModal = document.getElementById("genreMenu");
    const genreWrapper = document.getElementById("genreDropdownWrapper");
    let genreHoverTimer = null;

    function setGenreOpen(open) {
        if (!gerneBtn || !gerneModal) return;
        gerneModal.classList.toggle("hidden", !open);
        gerneModal.classList.toggle("hiddennav", open);
        gerneModal.classList.toggle("pointer-events-auto", open);
        gerneModal.classList.toggle("pointer-events-none", !open);
        gerneBtn.setAttribute("aria-expanded", String(open));
    }

    if (gerneBtn && gerneModal) {
        gerneBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            const isOpen = !gerneModal.classList.contains("hidden");
            setGenreOpen(!isOpen);
        });

        const hoverTarget = genreWrapper || gerneBtn;
        const supportsHover = window.matchMedia && window.matchMedia("(hover: hover)").matches;
        if (supportsHover) {
            hoverTarget.addEventListener("pointerenter", (e) => {
                if (e.pointerType === "touch") return;
                clearTimeout(genreHoverTimer);
                setGenreOpen(true);
            });
            hoverTarget.addEventListener("pointerleave", (e) => {
                if (e.pointerType === "touch") return;
                genreHoverTimer = setTimeout(() => setGenreOpen(false), 140);
            });
        }
    }

    // Mobile nav drawer (pure CSS .mc-burger animates via aria-expanded)
    const menuBtn = document.getElementById("Mobile-nav-btn");
    const navMenu = document.getElementById("NavMenu");

    function setMobileMenuOpen(open) {
        if (!menuBtn || !navMenu) return;
        navMenu.classList.toggle("hidden", !open);
        menuBtn.setAttribute("aria-expanded", String(open));
        updateHeaderHeight();
    }

    // Desktop & Mobile Search
    const searchBtn = document.getElementById("SearchBtn");
    const deskSearch = document.getElementById("desktopSearch");
    const deskSearchInput = document.getElementById("SearchInput");
    const mobileSearchBtn = document.getElementById("MobileSearchBtn");
    const mobileSearch = document.getElementById("MobileSearch");
    const mobileSearchInput = document.getElementById("MobileSearchInput");

    function setDesktopSearchOpen(open) {
        if (!deskSearch) return;
        deskSearch.classList.toggle("hidden", !open);
        if (searchBtn) searchBtn.setAttribute("aria-expanded", String(open));
        if (open && deskSearchInput) deskSearchInput.focus();
    }

    function setMobileSearchOpen(open) {
        if (!mobileSearch) return;
        mobileSearch.classList.toggle("hidden", !open);
        if (mobileSearchBtn) mobileSearchBtn.setAttribute("aria-expanded", String(open));
        if (open && mobileSearchInput) mobileSearchInput.focus();
        updateHeaderHeight();
    }

    if (menuBtn && navMenu) {
        menuBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            const opening = navMenu.classList.contains("hidden");
            if (opening) setMobileSearchOpen(false);
            setMobileMenuOpen(opening);
        });
    }

    if (searchBtn && deskSearch) {
        searchBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            const opening = deskSearch.classList.contains("hidden");
            if (opening) setGenreOpen(false);
            setDesktopSearchOpen(opening);
        });
    }

    if (mobileSearchBtn && mobileSearch) {
        mobileSearchBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            const opening = mobileSearch.classList.contains("hidden");
            if (opening) setMobileMenuOpen(false);
            setMobileSearchOpen(opening);
        });
    }

    // Click outside & Escape key close overlays cleanly
    document.addEventListener("click", (e) => {
        if (gerneModal && !gerneModal.classList.contains("hidden")) {
            if (!(genreWrapper && genreWrapper.contains(e.target))) {
                setGenreOpen(false);
            }
        }
        if (deskSearch && !deskSearch.classList.contains("hidden")) {
            if (!deskSearch.contains(e.target) && !(searchBtn && searchBtn.contains(e.target))) {
                setDesktopSearchOpen(false);
            }
        }
        if (mobileSearch && !mobileSearch.classList.contains("hidden")) {
            if (!mobileSearch.contains(e.target) && !(mobileSearchBtn && mobileSearchBtn.contains(e.target))) {
                setMobileSearchOpen(false);
            }
        }
        if (navMenu && !navMenu.classList.contains("hidden")) {
            if (!navMenu.contains(e.target) && !(menuBtn && menuBtn.contains(e.target))) {
                setMobileMenuOpen(false);
            }
        }
    });

    document.addEventListener("keydown", (e) => {
        if (e.key !== "Escape") return;
        setGenreOpen(false);
        setDesktopSearchOpen(false);
        setMobileSearchOpen(false);
        setMobileMenuOpen(false);
    });

    // Featured carousel single-scroll controls (no double-scroll with inline onclick)
    const featureContainer = document.getElementById("featurecontain");
    const scrollLeft = document.getElementById("ScrollLeft");
    const scrollRight = document.getElementById("ScrollRight");
    if (featureContainer) {
        if (scrollLeft) {
            scrollLeft.addEventListener("click", () => {
                featureContainer.scrollBy({ left: -320, behavior: "smooth" });
            });
        }
        if (scrollRight) {
            scrollRight.addEventListener("click", () => {
                featureContainer.scrollBy({ left: 320, behavior: "smooth" });
            });
        }
    }
})();

// Star rating widget (CSRF-protected)
document.addEventListener("DOMContentLoaded", () => {
    const container = document.getElementById("starRating");
    if (!container) return;

    const stars = Array.from(container.querySelectorAll(".star"));
    const ratingValueDisplay = document.getElementById("ratingValue");
    const averageRatingDisplay = document.getElementById("averageRating");
    const videoId = container.dataset.videoId;
    const storageKey = `video_rating_${videoId}`;

    let currentRating = 0;

    function updateStars(rating, isUser = false) {
        const targetRating = parseFloat(rating);
        stars.forEach((star) => {
            const starValue = parseFloat(star.getAttribute("data-value"));
            star.classList.remove("full", "half");

            if (isUser || currentRating > 0) {
                if (starValue <= targetRating) star.classList.add("full");
            } else {
                if (starValue <= Math.floor(targetRating)) {
                    star.classList.add("full");
                } else if (starValue - 0.5 <= targetRating) {
                    star.classList.add("half");
                }
            }
        });
    }

    const savedRating = localStorage.getItem(storageKey);
    if (savedRating) {
        currentRating = parseFloat(savedRating);
        updateStars(currentRating, true);
        if (ratingValueDisplay) ratingValueDisplay.textContent = "Your rating saved";
    }

    fetch(`/rate/${videoId}`, { method: "GET" })
        .then((res) => res.json())
        .then((data) => {
            if (averageRatingDisplay) averageRatingDisplay.textContent = data.average_rating.toFixed(1);
            if (!savedRating) {
                updateStars(data.average_rating, false);
            }
        })
        .catch((err) => console.error("Fetch error:", err));

    stars.forEach((star) => {
        const val = star.getAttribute("data-value");

        star.addEventListener("mouseenter", () => updateStars(val, true));
        star.addEventListener("mouseleave", () => updateStars(currentRating || 0, currentRating > 0));

        star.addEventListener("click", () => {
            const csrfMeta = document.querySelector('meta[name="csrf-token"]');
            fetch(`/rate/${videoId}`, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": csrfMeta ? (csrfMeta.getAttribute("content") || "") : ""
                },
                body: JSON.stringify({ rating: parseFloat(val) })
            })
                .then((res) => res.json())
                .then((data) => {
                    currentRating = parseFloat(val);
                    localStorage.setItem(storageKey, val);
                    updateStars(currentRating, true);
                    if (averageRatingDisplay) averageRatingDisplay.textContent = data.average_rating.toFixed(1);
                });
        });
    });
});
