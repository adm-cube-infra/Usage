const accountMenu = document.querySelector(".account-menu");
const accountTrigger = accountMenu.querySelector("summary");
const logoutForm = accountMenu.querySelector("form");
const logoutButton = logoutForm.querySelector("button");
const logoutError = logoutForm.querySelector("[role=alert]");

document.addEventListener("click", (event) => {
  if (accountMenu.open && !accountMenu.contains(event.target)) accountMenu.open = false;
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || !accountMenu.open) return;
  accountMenu.open = false;
  accountTrigger.focus();
});

logoutForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (logoutButton.disabled) return;
  logoutButton.disabled = true;
  logoutError.hidden = true;
  try {
    const response = await fetch("/auth/api/csrf", { mode: "same-origin" });
    if (response.status === 401) {
      window.location.assign("/");
      return;
    }
    if (!response.ok) throw new Error("CSRF token unavailable");
    const { csrf } = await response.json();
    logoutForm.elements.namedItem("csrf").value = csrf;
    logoutForm.submit();
  } catch {
    logoutError.hidden = false;
    logoutButton.disabled = false;
    if (accountMenu.open) logoutButton.focus();
  }
});
