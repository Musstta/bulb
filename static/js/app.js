const initialStateData = window.BULB_BOOT.initial;
const defaultPresets = window.BULB_BOOT.defaultPresets;
const ctMin = Number(window.BULB_BOOT.ctMin);
const ctMax = Number(window.BULB_BOOT.ctMax);
const statusDot = document.getElementById("status-dot");
const connectionState = document.getElementById("connection-state");
const ipPill = document.querySelector(".ip-pill");
const powerButton = document.getElementById("power-button");
const powerTarget = document.getElementById("power-target");
const powerButtonLabel = document.getElementById("power-button-label");
const brightnessSlider = document.getElementById("brightness-slider");
const brightnessValue = document.getElementById("brightness-value");
const lightModeField = document.getElementById("light-mode");
const modeButtons = document.querySelectorAll(".mode-btn");
const temperatureBlock = document.getElementById("temperature-block");
const colorBlock = document.getElementById("color-block");
const temperatureSlider = document.getElementById("temperature-slider");
const temperatureValue = document.getElementById("temperature-value");
const colorPicker = document.getElementById("color-picker");
const colorValueField = document.getElementById("color-value");
const colorChip = document.getElementById("color-chip");
const presetGrid = document.getElementById("preset-grid");
const presetHint = document.getElementById("preset-hint");
const presetEditToggle = document.getElementById("preset-edit-toggle");
const modeValue = document.getElementById("mode-value");
const ctValue = document.getElementById("ct-value");
const lastUpdated = document.getElementById("last-updated");
const inlineNote = document.getElementById("inline-note");
const tuneForm = document.getElementById("tune-form");
const toast = document.getElementById("toast");
const toastText = document.getElementById("toast-text");
const presetStorageKey = "miot-presets-v2:" + window.BULB_BOOT.deviceModel;
const FAST_POLL_MS = 2200;
const NORMAL_POLL_MS = 6500;
let pollTimer = null;
let toastTimer = null;
let lastConnected = Boolean(initialStateData.connected);
let isSubmitting = false;
let presetEditMode = false;
let presets = [];
let colorWheel = null;
let isWheelActive = false;
let isSyncingWheel = false;

const motionOK = () =>
    Boolean(window.gsap) && !window.matchMedia("(prefers-reduced-motion: reduce)").matches;

function showToast(text, tone = "info", duration = 1500) {
    if (!toast || !toastText) return;
    toastText.textContent = text;
    toast.classList.remove("hidden", "ok", "warn", "error");
    if (tone === "ok") toast.classList.add("ok");
    if (tone === "warn") toast.classList.add("warn");
    if (tone === "error") toast.classList.add("error");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
        toast.classList.add("hidden");
    }, Math.max(duration, 800));
}

function clampNumber(value, min, max, fallback) {
    const parsed = Number(value);
    if (!Number.isFinite(parsed)) return fallback;
    if (parsed < min) return min;
    if (parsed > max) return max;
    return Math.round(parsed);
}

function toHex(value) {
    if (typeof value === "number") {
        return `#${value.toString(16).padStart(6, "0")}`;
    }
    if (typeof value === "string") {
        if (value.startsWith("#") && value.length >= 7) return value.slice(0, 7);
        const parsed = Number(value);
        if (!Number.isNaN(parsed)) {
            return `#${parsed.toString(16).padStart(6, "0")}`;
        }
    }
    return "#ffffff";
}

function modeLabel(rawValue) {
    const parsed = Number(rawValue);
    if (!Number.isFinite(parsed)) return "--";
    if (parsed === 2) return "Color Temp";
    if (parsed === 1) return "Color";
    return String(parsed);
}

function formatUpdated(value) {
    if (!value) return "Waiting";
    const date = new Date(value);
    if (!date.getTime()) return String(value);
    return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function kelvinToPreviewHex(value) {
    const k = clampNumber(value, ctMin, ctMax, Math.round((ctMin + ctMax) / 2));
    if (window.LiveColor) {
        const [r, g, b] = window.LiveColor.kelvinToRgb(k);
        return window.LiveColor.hexFromTriplet(r, g, b);
    }
    const ratio = (k - ctMin) / Math.max(ctMax - ctMin, 1);
    const warm = [230, 124, 29];
    const cool = [221, 232, 255];
    const r = Math.round(warm[0] + (cool[0] - warm[0]) * ratio);
    const g = Math.round(warm[1] + (cool[1] - warm[1]) * ratio);
    const b = Math.round(warm[2] + (cool[2] - warm[2]) * ratio);
    return `#${r.toString(16).padStart(2, "0")}${g.toString(16).padStart(2, "0")}${b.toString(16).padStart(2, "0")}`;
}

function setConnectionState(connected) {
    if (!statusDot || !connectionState) return;
    statusDot.classList.toggle("online", connected);
    connectionState.textContent = connected ? "Online" : "Offline";
    if (ipPill) ipPill.textContent = connected ? "LAN" : "Retry";
}

function applyPowerState(power) {
    const isOn = String(power || "").toLowerCase() === "on";
    if (powerButton) powerButton.classList.toggle("is-on", isOn);
    if (powerButtonLabel) powerButtonLabel.textContent = isOn ? "On" : "Off";
    if (powerTarget) powerTarget.value = isOn ? "off" : "on";
}

function updateSliderFill(slider) {
    if (!slider) return;
    const min = Number(slider.min) || 0;
    const max = Number(slider.max) || 100;
    const pct = ((Number(slider.value) - min) / Math.max(max - min, 1)) * 100;
    slider.style.setProperty("--pct", `${pct}%`);
}

// Instant ambient preview of what the user is dialing in, before Apply.
function previewLive() {
    if (!window.LiveColor) return;
    const isOn = powerButton ? powerButton.classList.contains("is-on") : false;
    window.LiveColor.update({
        power: isOn ? "on" : "off",
        colorMode: lightModeField && lightModeField.value === "color" ? 1 : 2,
        rgb: colorValueField ? colorValueField.value : undefined,
        ct: temperatureSlider ? temperatureSlider.value : undefined,
        bright: brightnessSlider ? brightnessSlider.value : undefined,
        connected: lastConnected,
    });
}

function applyBrightness(value, overwrite = false) {
    if (value === undefined || value === null) return;
    if (brightnessValue) brightnessValue.textContent = String(value);
    if (brightnessSlider && (overwrite || document.activeElement !== brightnessSlider)) {
        brightnessSlider.value = String(value);
    }
    updateSliderFill(brightnessSlider);
}

function applyTemperature(value, overwrite = false) {
    if (value === undefined || value === null) return;
    const temperature = clampNumber(value, ctMin, ctMax, Math.round((ctMin + ctMax) / 2));
    if (temperatureValue) temperatureValue.textContent = `${temperature} K`;
    if (temperatureSlider && (overwrite || document.activeElement !== temperatureSlider)) {
        temperatureSlider.value = String(temperature);
    }
    updateSliderFill(temperatureSlider);
}

function applyColor(value, overwrite = false) {
    const hex = toHex(value);
    if (colorChip) colorChip.style.background = hex;
    if (colorPicker && (overwrite || document.activeElement !== colorPicker)) {
        colorPicker.value = hex;
    }
    if (colorValueField) {
        colorValueField.value = hex;
    }
    if (colorWheel && !isWheelActive) {
        isSyncingWheel = true;
        try {
            colorWheel.color.hexString = hex;
        } catch (_error) {
            /* invalid hex — keep wheel as-is */
        }
        isSyncingWheel = false;
    }
}

function setLightMode(mode) {
    const normalized = mode === "color" ? "color" : "temperature";
    if (lightModeField) lightModeField.value = normalized;
    modeButtons.forEach((button) => {
        button.classList.toggle("active", button.dataset.mode === normalized);
    });
    if (temperatureBlock) temperatureBlock.classList.toggle("hidden", normalized !== "temperature");
    if (colorBlock) colorBlock.classList.toggle("hidden", normalized !== "color");
    return normalized;
}

function normalizePreset(rawPreset, index) {
    const fallback = defaultPresets[index] || defaultPresets[0] || {};
    const preset = rawPreset && typeof rawPreset === "object" ? rawPreset : {};
    const mode = preset.mode === "color" ? "color" : (fallback.mode === "color" ? "color" : "temperature");
    const temperature = clampNumber(
        preset.temperature !== undefined ? preset.temperature : fallback.temperature,
        ctMin,
        ctMax,
        clampNumber(initialStateData?.state?.ct, ctMin, ctMax, Math.round((ctMin + ctMax) / 2)),
    );
    return {
        name: String(preset.name || fallback.name || `Preset ${index + 1}`).slice(0, 24),
        mode,
        brightness: clampNumber(
            preset.brightness !== undefined ? preset.brightness : fallback.brightness,
            1,
            100,
            50,
        ),
        temperature,
        color: toHex(preset.color || fallback.color || "#ffd89a"),
    };
}

function loadPresets() {
    const defaults = defaultPresets.map((preset, index) => normalizePreset(preset, index));
    try {
        const raw = window.localStorage.getItem(presetStorageKey);
        if (!raw) return defaults;
        const parsed = JSON.parse(raw);
        if (!Array.isArray(parsed)) return defaults;
        return defaults.map((_preset, index) => normalizePreset(parsed[index], index));
    } catch (_error) {
        return defaults;
    }
}

function persistPresets() {
    try {
        window.localStorage.setItem(presetStorageKey, JSON.stringify(presets));
    } catch (_error) {
        return;
    }
}

function applyPreset(preset) {
    setLightMode(preset.mode);
    applyBrightness(preset.brightness, true);
    if (preset.mode === "temperature") {
        applyTemperature(preset.temperature, true);
    } else {
        applyColor(preset.color, true);
    }
    previewLive();
    if (navigator.vibrate) navigator.vibrate(8);
    showToast(`${preset.name} loaded`, "warn", 800);
}

function saveCurrentToPreset(index) {
    const current = presets[index];
    if (!current) return;
    const mode = lightModeField && lightModeField.value === "color" ? "color" : "temperature";
    const nextPreset = normalizePreset(
        {
            ...current,
            mode,
            brightness: brightnessSlider ? brightnessSlider.value : current.brightness,
            temperature: temperatureSlider ? temperatureSlider.value : current.temperature,
            color: colorValueField ? colorValueField.value : current.color,
        },
        index,
    );
    presets[index] = nextPreset;
    persistPresets();
    renderPresetGrid();
    if (navigator.vibrate) navigator.vibrate(8);
    showToast(`Saved ${nextPreset.name}`, "ok", 900);
}

function renderPresetGrid() {
    if (!presetGrid) return;
    presetGrid.innerHTML = "";
    presets.forEach((preset, index) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = `preset-btn${presetEditMode ? " editing" : ""}`;
        button.style.setProperty(
            "--swatch",
            preset.mode === "temperature" ? kelvinToPreviewHex(preset.temperature) : toHex(preset.color),
        );
        button.setAttribute(
            "aria-label",
            `${preset.name} ${preset.mode === "temperature" ? `${preset.temperature}K` : "Color"} ${preset.brightness}%`,
        );

        const name = document.createElement("span");
        name.className = "preset-name";
        name.textContent = preset.name;
        const meta = document.createElement("span");
        meta.className = "preset-meta";
        meta.textContent = preset.mode === "temperature"
            ? `${preset.temperature} K · ${preset.brightness}%`
            : `Color · ${preset.brightness}%`;
        button.append(name, meta);

        button.addEventListener("click", () => {
            if (motionOK()) {
                window.gsap.fromTo(
                    button,
                    { scale: 0.94 },
                    { scale: 1, duration: 0.3, ease: "back.out(2.5)", clearProps: "scale" },
                );
            }
            if (presetEditMode) {
                saveCurrentToPreset(index);
            } else {
                applyPreset(preset);
            }
        });
        presetGrid.appendChild(button);
    });

    if (presetHint) {
        presetHint.textContent = presetEditMode
            ? "Editing: tap a slot to save."
            : "Tap preset, then apply.";
    }
    if (presetEditToggle) {
        presetEditToggle.classList.toggle("is-editing", presetEditMode);
        presetEditToggle.textContent = presetEditMode ? "Done" : "Edit";
    }
}

function renderState(payload) {
    const state = payload && payload.state ? payload.state : {};
    const connected = Boolean(payload && payload.connected) && !state.error;
    setConnectionState(connected);
    applyPowerState(state.power);
    if (!isSubmitting) {
        applyBrightness(state.bright);
        applyTemperature(state.ct);
        applyColor(state.rgb);
    }

    if (modeValue) modeValue.textContent = modeLabel(state.color_mode);
    if (ctValue) {
        const rawCt = Number(state.ct);
        ctValue.textContent = Number.isFinite(rawCt) ? `${Math.round(rawCt)} K` : "--";
    }
    if (lastUpdated) lastUpdated.textContent = formatUpdated(payload ? payload.updated : null);

    if (inlineNote) {
        if (state.error) {
            inlineNote.textContent = state.error;
            inlineNote.classList.add("error");
        } else {
            inlineNote.textContent = connected ? "" : "Offline";
            inlineNote.classList.toggle("error", !connected);
        }
    }

    lastConnected = connected;

    if (window.LiveColor) {
        window.LiveColor.update({
            power: state.power,
            colorMode: state.color_mode,
            rgb: state.rgb,
            ct: state.ct,
            bright: state.bright,
            connected,
        });
    }
}

function schedulePoll(delayMs) {
    if (pollTimer) clearTimeout(pollTimer);
    pollTimer = setTimeout(() => fetchState(false), delayMs);
}

function currentBaseDir() {
    const path = window.location.pathname || "/";
    if (path.endsWith("/")) return path;
    const idx = path.lastIndexOf("/");
    return idx >= 0 ? path.slice(0, idx + 1) : "/";
}

function uniqueCandidates(list) {
    const seen = new Set();
    const out = [];
    list.forEach((item) => {
        if (!item || seen.has(item)) return;
        seen.add(item);
        out.push(item);
    });
    return out;
}

async function fetchWith404Fallback(candidates, options) {
    let lastResponse = null;
    let lastUrl = candidates[0] || "";
    for (const candidate of candidates) {
        const response = await fetch(candidate, options);
        lastResponse = response;
        lastUrl = candidate;
        if (response.status !== 404) {
            return { response, url: candidate };
        }
    }
    return { response: lastResponse, url: lastUrl };
}

async function fetchState(loud = false) {
    try {
        const nonce = Date.now();
        const baseDir = currentBaseDir();
        const stateCandidates = uniqueCandidates([
            `${baseDir}state?_=${nonce}`,
            `${baseDir}state/?_=${nonce}`,
            `./state?_=${nonce}`,
            `./state/?_=${nonce}`,
            `/state?_=${nonce}`,
            `/state/?_=${nonce}`,
            `state?_=${nonce}`,
            `state/?_=${nonce}`,
        ]);
        const { response } = await fetchWith404Fallback(stateCandidates, {});
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        renderState(data);
        if (loud) {
            if (data.connected && !(data.state && data.state.error)) {
                showToast("State synced", "ok", 1200);
            } else {
                showToast("Reconnecting...", "warn", 1200);
            }
        }
        schedulePoll(data.connected ? NORMAL_POLL_MS : FAST_POLL_MS);
    } catch (error) {
        setConnectionState(false);
        if (inlineNote) {
            inlineNote.textContent = "Controller lost connection. Retrying...";
            inlineNote.classList.add("error");
        }
        showToast(error && error.message ? error.message : "Connection error", "error", 1500);
        schedulePoll(FAST_POLL_MS);
    }
}

async function postWithSlashFallback(url, options) {
    const baseDir = currentBaseDir();
    let segment = "";
    try {
        const parsed = new URL(url, window.location.href);
        const parts = parsed.pathname.split("/").filter(Boolean);
        segment = parts[parts.length - 1] || "";
    } catch (_error) {
        segment = "";
    }
    const fallbackSegment = segment || "command";
    const candidates = uniqueCandidates([
        url,
        `${baseDir}${fallbackSegment}/`,
        `${baseDir}${fallbackSegment}`,
        `./${fallbackSegment}/`,
        `./${fallbackSegment}`,
        `/${fallbackSegment}/`,
        `/${fallbackSegment}`,
        `${fallbackSegment}/`,
        `${fallbackSegment}`,
    ]);
    const { response, url: matchedUrl } = await fetchWith404Fallback(candidates, options);
    return { response, matchedUrl };
}

function attachAsyncForm(form) {
    if (!form) return;
    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const label = form.dataset.actionLabel || "Working";
        const actionUrl = form.getAttribute("action") || "";
        if (!actionUrl) {
            showToast("Form action missing", "error", 2000);
            return;
        }
        showToast(`${label}...`, "warn", 900);
        const payload = new FormData(form);
        isSubmitting = true;
        try {
            const { response, matchedUrl } = await postWithSlashFallback(actionUrl, {
                method: form.method || "POST",
                body: payload,
                headers: { "X-Requested-With": "XMLHttpRequest" },
            });
            const contentType = response.headers.get("content-type") || "";
            const data = contentType.includes("application/json")
                ? await response.json()
                : null;
            if (!response.ok || (data && data.success === false)) {
                const message =
                    (data && (data.message || data.error))
                    || `HTTP ${response.status} (${matchedUrl || actionUrl})`;
                throw new Error(message);
            }
            if (navigator.vibrate) navigator.vibrate(12);
            await fetchState(true);
        } catch (error) {
            const message = error && error.message ? error.message : "Command failed";
            showToast(message, "error", 2000);
            await fetchState(false);
        } finally {
            isSubmitting = false;
        }
    });
}

if (brightnessSlider) {
    brightnessSlider.addEventListener("input", (event) => {
        applyBrightness(event.target.value, true);
        previewLive();
    });
}

if (temperatureSlider) {
    temperatureSlider.addEventListener("input", (event) => {
        applyTemperature(event.target.value, true);
        previewLive();
    });
}

if (colorPicker) {
    colorPicker.addEventListener("input", (event) => {
        applyColor(event.target.value, true);
        previewLive();
    });
}

modeButtons.forEach((button) => {
    button.addEventListener("click", () => {
        const mode = button.dataset.mode === "color" ? "color" : "temperature";
        setLightMode(mode);
        previewLive();
        if (navigator.vibrate) navigator.vibrate(6);
    });
});

if (presetEditToggle) {
    presetEditToggle.addEventListener("click", () => {
        presetEditMode = !presetEditMode;
        renderPresetGrid();
        showToast(presetEditMode ? "Preset edit mode enabled" : "Preset edit mode disabled", "warn", 900);
    });
}

presets = loadPresets();
renderPresetGrid();
setLightMode(lightModeField ? lightModeField.value : "temperature");

if (window.LiveColor && temperatureSlider) {
    temperatureSlider.style.setProperty("--ct-track", window.LiveColor.kelvinGradientCSS(ctMin, ctMax, 7));
}
updateSliderFill(brightnessSlider);
updateSliderFill(temperatureSlider);

// Premium color wheel (iro.js); the native <input type=color> stays in the
// DOM as a no-JS fallback and keeps carrying the "color" form field.
const iroMount = document.getElementById("iro-mount");
if (window.iro && iroMount) {
    const mountWidth = iroMount.clientWidth || (colorBlock ? colorBlock.clientWidth : 0);
    colorWheel = new window.iro.ColorPicker(iroMount, {
        width: Math.max(200, Math.min(280, mountWidth || 260)),
        color: (colorValueField && colorValueField.value) || "#ffffff",
        layout: [
            { component: window.iro.ui.Wheel },
            { component: window.iro.ui.Slider, options: { sliderType: "value" } },
        ],
        handleRadius: 11,
        wheelLightness: false,
        borderWidth: 0,
        margin: 14,
    });
    if (colorBlock) colorBlock.classList.add("iro-active");
    colorWheel.on("input:start", () => {
        isWheelActive = true;
    });
    colorWheel.on("input:end", () => {
        isWheelActive = false;
    });
    colorWheel.on("color:change", (color) => {
        if (isSyncingWheel) return;
        const hex = color.hexString;
        if (colorPicker) colorPicker.value = hex;
        if (colorValueField) colorValueField.value = hex;
        if (colorChip) colorChip.style.background = hex;
        previewLive();
    });
}

attachAsyncForm(document.getElementById("power-form"));
attachAsyncForm(tuneForm);
attachAsyncForm(document.getElementById("reconnect-form"));

renderState(initialStateData);
fetchState(!lastConnected);

if (motionOK()) {
    const tl = window.gsap.timeline({ defaults: { ease: "power3.out" } });
    tl.from(".app-header", { y: -14, autoAlpha: 0, duration: 0.5 })
        .from(".hero-panel", { y: 18, autoAlpha: 0, duration: 0.55 }, "-=0.3")
        .from(".control-panel", { y: 16, autoAlpha: 0, duration: 0.5 }, "-=0.35")
        .from(".meta-panel > *", { y: 14, autoAlpha: 0, duration: 0.45, stagger: 0.06 }, "-=0.3")
        .from(".preset-btn", { y: 10, autoAlpha: 0, duration: 0.35, stagger: 0.04 }, "-=0.35");
}

window.BulbApp = { renderState, fetchState };
