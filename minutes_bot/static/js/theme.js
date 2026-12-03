"use strict";
/* Loaded in <head> so the saved theme applies before the page is drawn (no white flash).
   "auto" follows the operating system; "light" or "dark" override it. */
(function () {
  var saved = null;
  try { saved = localStorage.getItem("theme"); } catch (e) { /* private mode */ }
  if (saved === "light" || saved === "dark") document.documentElement.dataset.theme = saved;
})();
