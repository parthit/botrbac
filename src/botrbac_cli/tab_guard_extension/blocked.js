const from = new URLSearchParams(location.search).get("from") || "";
let host = "";
try {
  const url = new URL(from);
  if (/^https?:$/.test(url.protocol)) {
    host = url.hostname;
    document.getElementById("back").href = url.href;
  }
} catch {
  // no usable address: leave the link inert
}
document.getElementById("host").textContent = host || "another site";

// The role's page on the website, as the popup links it: only an http(s) site botrbac named.
chrome.storage.local
  .get("status")
  .then(({ status }) => {
    if (status && /^https?:\/\//.test(status.site || "")) {
      const role = document.getElementById("role");
      role.href = status.site + "/terminal/roles";
      role.hidden = false;
    }
  })
  .catch(() => {});
