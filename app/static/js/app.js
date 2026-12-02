// Confirm dialogs for destructive forms. The message lives in a data-confirm
// attribute (HTML-escaped by Jinja) instead of inline JavaScript, so a
// crafted equipment/task name can never be executed as script.
document.addEventListener('submit', function (e) {
  const msg = e.target.dataset && e.target.dataset.confirm;
  if (msg && !window.confirm(msg)) e.preventDefault();
});
