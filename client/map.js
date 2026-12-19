"use strict";

const search = document.getElementById("location-search");
const batches = document.getElementById("location-batches");
const statusLine = document.getElementById("location-status");
const results = document.getElementById("location-results");
const mapElement = document.getElementById("centers-map");
const unavailable = document.getElementById("map-unavailable");
const number = new Intl.NumberFormat("fa-IR");
let map;
let markers;
let requestInFlight;
let inputTimer;
let rendered;
let centered = false;

if (window.L) {
  mapElement.hidden = false;
  map = L.map(mapElement).setView([35.70, 51.40], 12);
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
  }).on("tileerror", () => { unavailable.hidden = false; }).addTo(map);
  markers = L.layerGroup().addTo(map);
} else {
  unavailable.hidden = false;
}

function render(points) {
  statusLine.textContent = points.length
    ? `${number.format(points.length)} مرکز`
    : "مرکزی با این فیلترها پیدا نشد.";
  const signature = JSON.stringify(points);
  if (rendered === signature) return;
  rendered = signature;
  markers?.clearLayers();
  const items = points.map((point) => {
    const item = document.createElement("li");
    const label = document.createElement("bdi");
    label.textContent = point.label;
    if (map) {
      const marker = L.circleMarker([point.lat, point.lng], {
        radius: 8, color: "#12644d", fillOpacity: 0.8,
      }).bindTooltip(label.cloneNode(true), { className: "location-label" }).addTo(markers);
      const button = document.createElement("button");
      button.type = "button";
      button.className = "small secondary";
      button.append(label);
      button.addEventListener("click", () => {
        map.setView(marker.getLatLng(), Math.max(map.getZoom(), 14));
        marker.openTooltip();
      });
      item.append(button);
    } else {
      item.append(label);
    }
    item.append(` · گروه ${number.format(point.batch)}`);
    return item;
  });
  results.replaceChildren(...items);
  if (map && points.length && !centered) {
    map.fitBounds(points.map(({ lat, lng }) => [lat, lng]), { padding: [24, 24], maxZoom: 14 });
    centered = true;
  }
}

async function refresh() {
  requestInFlight?.abort();
  const selected = [...batches.querySelectorAll("input:checked")];
  if (selected.length === 0) {
    render([]);
    return;
  }
  const params = new URLSearchParams({ q: search.value.trim() });
  selected.forEach((input) => params.append("batch", input.value));
  const controller = new AbortController();
  requestInFlight = controller;
  try {
    const response = await fetch(`/api/v1/locations?${params}`, {
      cache: "no-store", signal: controller.signal,
    });
    if (!response.ok) throw new Error("Location request failed");
    const points = await response.json();
    if (!controller.signal.aborted) render(points);
  } catch (error) {
    if (!controller.signal.aborted) {
      statusLine.textContent = "دریافت مراکز ناموفق بود. دوباره تلاش می‌شود.";
    }
  } finally {
    if (requestInFlight === controller) requestInFlight = null;
  }
}

search.addEventListener("input", () => {
  requestInFlight?.abort();
  clearTimeout(inputTimer);
  inputTimer = setTimeout(refresh, 200);
});
batches.addEventListener("change", refresh);
refresh();
setInterval(() => { if (!requestInFlight) refresh(); }, 5000);
