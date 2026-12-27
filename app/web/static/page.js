// Keeps the parts marked data-live up to date, and says so when that stops.
const EVERY = 2000;
const live = () => [...document.querySelectorAll("[data-live]")];
const news = root => [...root.querySelectorAll("[data-news]")].map(e => e.textContent.trim());
const updated = document.getElementById("updated");
const shown = {};
let last = updated?.textContent, failed = 0;

function swap(old, fresh) {
  shown[old.id] ??= old.innerHTML;
  if (fresh.innerHTML === shown[old.id]) return;
  const before = news(old), focus = document.activeElement;
  const mine = old.contains(focus) && (focus.id || focus.closest("details[id]")?.id);
  shown[old.id] = fresh.innerHTML;
  for (const d of old.querySelectorAll("details[id]")) {
    const same = fresh.querySelector("#" + CSS.escape(d.id));
    if (same) same.open = d.open;
  }
  old.replaceChildren(...fresh.childNodes);
  if (mine) {
    const target = document.getElementById(mine);
    (target?.querySelector("summary") ?? target)?.focus({ preventScroll: true });
  }
  const added = news(old).filter(text => !before.includes(text));
  if (added.length) document.getElementById("news").textContent = added.join(". ");
}

function say(text, stopped) {
  if (updated.textContent !== text) updated.textContent = text;
  updated.classList.toggle("stopped", stopped);
}

async function refresh() {
  if (!document.hidden) {
    try {
      // after a refused form the address is the form's own, which cannot be fetched
      const menuLink = document.querySelector("nav a[aria-current]").href;
      const url = new URL(new URL(menuLink).pathname === location.pathname ? location.href : menuLink);
      url.searchParams.delete("said");
      const answer = await fetch(url, { signal: AbortSignal.timeout(10000) });
      const page = new DOMParser().parseFromString(await answer.text(), "text/html");
      if (answer.ok && !page.getElementById("updated")) return say("Logged out. Reload to log in again", true);
      if (!answer.ok) throw new Error(answer.status);
      for (const old of live()) {
        const fresh = page.getElementById(old.id);
        if (fresh) swap(old, fresh);
      }
      last = page.getElementById("updated").textContent;
      failed = 0;
      say(last, false);
    } catch {
      if (++failed > 1) say(`Not updating. ${last}`, true);
    }
  }
  setTimeout(refresh, EVERY);
}

const at = document.getElementById("at"), late = document.getElementById("late");
const checkHours = () => {
  const time = at.value.slice(11, 16), { opens, closes } = at.dataset;
  const text = time && (time < opens || time >= closes) ? `This rings outside the usual call hours, ${opens} to ${closes}.` : "";
  if (late.textContent !== text) late.textContent = text;
};
at?.addEventListener("input", checkHours);
if (at) checkHours();

for (const field of document.querySelectorAll("[data-send]")) field.addEventListener("change", () => field.form.requestSubmit());

document.addEventListener("submit", event => {
  const form = event.target;
  if (form.dataset.confirm && !confirm(form.dataset.confirm)) return event.preventDefault();
  setTimeout(() => form.querySelectorAll("button").forEach(b => (b.disabled = true)));  // after its value was read
});
// a page restored by the Back button would keep its buttons off
addEventListener("pageshow", () => document.querySelectorAll("button:disabled").forEach(b => (b.disabled = false)));
if (location.search.includes("said=")) history.replaceState(null, "", location.pathname);
if (updated && live().length) setTimeout(refresh, EVERY);

// the words of a recorded call, as it plays
for (const audio of document.querySelectorAll(".call audio")) {
  const list = audio.parentElement.querySelector("ol");
  audio.addEventListener("play", () => {
    for (const other of document.querySelectorAll(".call audio")) if (other !== audio) other.pause();
  });
  audio.addEventListener("timeupdate", () => {
    const line = [...list.children].filter((li) => Number(li.dataset.at) <= audio.currentTime).pop();
    if (!line || line.classList.contains("now")) return;
    for (const li of list.children) li.classList.toggle("now", li === line);
    list.scrollTop = line.offsetTop - 60;
  });
}
