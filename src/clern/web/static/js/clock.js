// clern: the world's clock. A classic script in the head, so it runs before the page is
// first drawn.
//
// The world behind the pages (the World section of app.css) lives on cycles of a few
// seconds. Each page would start them over, and going from page to page the island would
// jump back and the light flicker. Instead every cycle starts as far into itself as the
// wall clock says: --world-clock is a negative animation delay, the seconds since a common
// beginning, so one page takes over the motion where the last one left it. 1980 s is a
// multiple of every cycle there (4, 9, 11 and 60 s).

const PERIOD = 1980;

function setWorldClock() {
  const seconds = (Date.now() / 1000) % PERIOD;
  document.documentElement.style.setProperty("--world-clock", `${-seconds.toFixed(3)}s`);
}

setWorldClock();
// A page brought back from the browser's cache comes with the clock it was left with.
addEventListener("pageshow", (event) => {
  if (event.persisted) setWorldClock();
});
