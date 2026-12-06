(() => {
    const template = document.getElementById("mobileTopbarControls");
    const actions = document.querySelector(
        ".assignment-topbar-inner > .assignment-topbar-actions, " +
        ".manning-topbar-inner > .manning-topbar-right, " +
        ".cb-open-topbar-inner > .cb-open-top-actions",
    );
    if (!template || !actions) return;
    const controls = template.content.firstElementChild.cloneNode(true);
    const toggle = controls.querySelector("button");
    const root = actions.parentElement;
    actions.id ||= "mobileTopbarActions";
    toggle.setAttribute("aria-controls", actions.id);
    actions.before(controls);
    root.classList.add("has-mobile-topbar");
    actions.classList.add("mobile-topbar-actions");

    const setOpen = (open) => {
        root.classList.toggle("is-mobile-menu-open", open);
        toggle.setAttribute("aria-expanded", String(open));
    };
    toggle.addEventListener("click", () => setOpen(toggle.getAttribute("aria-expanded") !== "true"));
    document.addEventListener("click", (event) => {
        if (!root.contains(event.target) || event.target.closest('[data-bs-toggle="modal"], [data-bs-toggle="offcanvas"]')) {
            setOpen(false);
        }
    });
    root.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || toggle.getAttribute("aria-expanded") !== "true" ||
            event.target.closest(".dropdown")?.querySelector(".dropdown-menu.show")) return;
        setOpen(false);
        toggle.focus();
    });
    matchMedia("(max-width: 700px)").addEventListener("change", () => setOpen(false));

    const sidebar = root.querySelector("#manningSidebarToggle");
    if (sidebar) {
        const shortcut = document.createElement("button");
        shortcut.type = "button";
        shortcut.className = "mobile-topbar-sidebar";
        shortcut.textContent = "Manning 메뉴";
        shortcut.addEventListener("click", () => {
            setOpen(false);
            sidebar.click();
        });
        actions.prepend(shortcut);
    }
})();
