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

async function showCubeAvatar(icon) {
  const response = await fetch(icon.dataset.portal + "/cube-sessions/api/my-avatar", {
    method: "POST",
    body: icon.dataset.subject,
    credentials: "include",
    cache: "no-store",
    redirect: "error",
    referrerPolicy: "no-referrer",
    signal: AbortSignal.timeout(4000),
  });
  if (!response.ok) return;
  const data = await response.text();
  const size = 112;
  if (data.length !== size * size * 4) return;
  const rgb = atob(data);
  if (rgb.length !== size * size * 3) return;
  const canvas = document.createElement("canvas");
  canvas.className = "account-avatar";
  canvas.setAttribute("aria-hidden", "true");
  canvas.width = canvas.height = size;
  const ctx = canvas.getContext("2d");
  const pixels = ctx.createImageData(size, size);
  for (let i = 0, j = 0; i < rgb.length; i += 3, j += 4) {
    pixels.data[j] = rgb.charCodeAt(i);
    pixels.data[j + 1] = rgb.charCodeAt(i + 1);
    pixels.data[j + 2] = rgb.charCodeAt(i + 2);
    pixels.data[j + 3] = 255;
  }
  ctx.putImageData(pixels, 0, 0);
  icon.replaceWith(canvas);
}

const cubeSubject = accountTrigger.querySelector("[data-subject]")?.dataset.subject;
const accountAvatarIcon = accountTrigger.querySelector("[data-portal][data-subject]");
if (accountAvatarIcon) showCubeAvatar(accountAvatarIcon).catch(() => {}); // Keep the default icon offline.

// A tab may have missed single sign-out while hidden or in the back/forward cache.
function watchCubeSession(check) {
  let timer, generation = 0;
  function schedule(event) {
    if (event.type === "pageshow" && !event.persisted) return;
    clearTimeout(timer);
    const current = ++generation;
    if (document.hidden) return;
    timer = setTimeout(async () => {
      try {
        const expired = await check();
        if (expired && current === generation && !document.hidden) location.reload();
      } catch {
        // A network failure is not proof of logout. Retry on the next activation.
      }
    }, 100);
  }
  window.addEventListener("focus", schedule);
  window.addEventListener("pageshow", schedule);
  document.addEventListener("visibilitychange", schedule);
}
if (cubeSubject) watchCubeSession(async () => {
  const response = await fetch("/auth/api/session", {cache: "no-store", redirect: "manual"});
  window.cubeClockResponse?.(response);
  if (response.status === 401) return true;
  return response.ok && (await response.json()).subject !== cubeSubject;
});
