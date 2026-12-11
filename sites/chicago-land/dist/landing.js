// Keep the selected year and its parcel link in step with the visible photograph.
const historyPanel = document.querySelector(".parcel-history");
const strip = historyPanel.querySelector(".photographs");
const years = Array.from(historyPanel.querySelectorAll(".year-input"));
const playback = historyPanel.querySelector("#playback");
const motion = matchMedia("(prefers-reduced-motion: reduce)");
let playing = !motion.matches;
let visible = false;
let timer;

function syncPhoto() {
  if (!strip.clientWidth) return;
  const index = Math.max(0, Math.min(years.length - 1, Math.round(strip.scrollLeft / strip.clientWidth)));
  years[index].checked = true;
  for (let i = 0; i < strip.children.length; i++) {
    strip.children[i].setAttribute("aria-hidden", String(i !== index));
  }
}

function showPhoto(index, animate) {
  strip.scrollTo({left: index * strip.clientWidth, behavior: animate && !motion.matches ? "smooth" : "instant"});
}

function schedule() {
  clearTimeout(timer);
  playback.textContent = playing ? "Pause slideshow" : "Play slideshow";
  if (playing && visible && !document.hidden) {
    timer = setTimeout(() => {
      const next = (years.findIndex(input => input.checked) + 1) % years.length;
      showPhoto(next, next !== 0);
      schedule();
    }, 4500);
  }
}

function pause() {
  playing = false;
  schedule();
}

historyPanel.dataset.scroll = "";
playback.hidden = false;
strip.addEventListener("scroll", syncPhoto, {passive: true});
strip.addEventListener("pointerdown", pause);
strip.addEventListener("wheel", pause, {passive: true});
historyPanel.addEventListener("focusin", event => {
  if (event.target !== playback) pause();
});
for (const [index, input] of years.entries()) {
  input.addEventListener("change", () => {
    pause();
    showPhoto(index, false);
    syncPhoto();
  });
}
playback.addEventListener("click", () => { playing = !playing; schedule(); });
document.addEventListener("visibilitychange", schedule);
motion.addEventListener("change", () => { if (motion.matches) pause(); });
new IntersectionObserver(([entry]) => {
  visible = entry.isIntersecting;
  schedule();
}).observe(strip);
showPhoto(years.findIndex(input => input.checked), false);
syncPhoto();
