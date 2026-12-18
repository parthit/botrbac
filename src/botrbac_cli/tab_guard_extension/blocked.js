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
