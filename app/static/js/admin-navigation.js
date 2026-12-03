(() => {
  const navigation = document.getElementById("admin-navigation");
  const toggle = document.getElementById("admin-navigation-toggle");
  const links = document.getElementById("admin-navigation-links");
  const backdrop = document.querySelector("[data-close-admin-navigation].mobile-nav-backdrop");

  if (!navigation || !toggle || !links || !backdrop) return;

  const closeButton = links.querySelector("[data-close-admin-navigation]");
  const mobileViewport = window.matchMedia("(max-width: 860px)");
  const isDrawerOpen = () => mobileViewport.matches && navigation.open;

  function syncDrawerState(focusCloseButton = false) {
    const open = isDrawerOpen();
    backdrop.hidden = !open;
    document.body.classList.toggle("admin-navigation-open", open);
    toggle.setAttribute("aria-expanded", String(open));

    if (open && focusCloseButton && closeButton) {
      closeButton.focus({ preventScroll: true });
    }
  }

  function closeDrawer(returnFocus = false) {
    if (!navigation.open) return;
    navigation.open = false;
    syncDrawerState();
    if (returnFocus) toggle.focus({ preventScroll: true });
  }

  navigation.addEventListener("toggle", () => {
    syncDrawerState(navigation.open && mobileViewport.matches);
  });
  backdrop.addEventListener("click", () => closeDrawer(true));
  closeButton?.addEventListener("click", () => closeDrawer(true));

  links.addEventListener("click", (event) => {
    if (event.target.closest("a.nav-link") && mobileViewport.matches) {
      closeDrawer(false);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (!isDrawerOpen()) return;

    if (event.key === "Escape") {
      event.preventDefault();
      closeDrawer(true);
      return;
    }

    if (event.key !== "Tab") return;
    const focusable = Array.from(
      links.querySelectorAll('a[href], button:not([disabled])'),
    ).filter((element) => element.getClientRects().length > 0);
    if (!focusable.length) return;

    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });

  const handleViewportChange = () => {
    navigation.open = !mobileViewport.matches;
    syncDrawerState();
  };
  if (typeof mobileViewport.addEventListener === "function") {
    mobileViewport.addEventListener("change", handleViewportChange);
  } else {
    mobileViewport.addListener(handleViewportChange);
  }

  navigation.open = !mobileViewport.matches;
  syncDrawerState();
})();
