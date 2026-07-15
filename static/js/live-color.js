/*
 * LiveColor — reactive ambient engine.
 * Derives a single "live color" (RGB triplet + intensity 0..1) from the bulb's
 * real state and tweens it onto CSS custom properties on <html>:
 *   --live-rgb        "r g b" (space separated, for rgb(var(--live-rgb) / a))
 *   --live-intensity  0..1 (off/ember .. full brightness)
 *   --live-hex        #rrggbb convenience for SVG strokes / library handles
 * Everything visual (ambient glow, bulb, sliders, buttons) consumes these vars.
 */
(function () {
    "use strict";

    const root = document.documentElement;
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    const FALLBACK = { r: 255, g: 179, b: 102 };

    // Current animated values; GSAP tweens this proxy and writeVars flushes it.
    const live = { r: FALLBACK.r, g: FALLBACK.g, b: FALLBACK.b, i: 0 };
    let tween = null;

    function clamp(value, min, max) {
        return Math.min(max, Math.max(min, value));
    }

    // Tanner Helland's blackbody approximation, valid ~1000K..40000K.
    function kelvinToRgb(kelvin) {
        const t = clamp(Number(kelvin) || 4000, 1000, 40000) / 100;
        let r, g, b;
        if (t <= 66) {
            r = 255;
            g = clamp(99.4708025861 * Math.log(t) - 161.1195681661, 0, 255);
            b = t <= 19 ? 0 : clamp(138.5177312231 * Math.log(t - 10) - 305.0447927307, 0, 255);
        } else {
            r = clamp(329.698727446 * Math.pow(t - 60, -0.1332047592), 0, 255);
            g = clamp(288.1221695283 * Math.pow(t - 60, -0.0755148492), 0, 255);
            b = 255;
        }
        return [Math.round(r), Math.round(g), Math.round(b)];
    }

    function rgbIntToTriplet(value) {
        const parsed = Number(value);
        if (!Number.isFinite(parsed)) return null;
        const int = Math.round(parsed) & 0xffffff;
        return [(int >> 16) & 0xff, (int >> 8) & 0xff, int & 0xff];
    }

    function hexFromTriplet(r, g, b) {
        const to2 = (n) => Math.round(clamp(n, 0, 255)).toString(16).padStart(2, "0");
        return `#${to2(r)}${to2(g)}${to2(b)}`;
    }

    // CSS linear-gradient sampling the real blackbody curve, for the CT slider track.
    function kelvinGradientCSS(min, max, stops = 7) {
        const parts = [];
        for (let s = 0; s < stops; s += 1) {
            const ratio = s / (stops - 1);
            const [r, g, b] = kelvinToRgb(min + (max - min) * ratio);
            parts.push(`${hexFromTriplet(r, g, b)} ${Math.round(ratio * 100)}%`);
        }
        return `linear-gradient(90deg, ${parts.join(", ")})`;
    }

    function writeVars() {
        const r = Math.round(live.r);
        const g = Math.round(live.g);
        const b = Math.round(live.b);
        root.style.setProperty("--live-rgb", `${r} ${g} ${b}`);
        root.style.setProperty("--live-intensity", live.i.toFixed(3));
        root.style.setProperty("--live-hex", hexFromTriplet(r, g, b));
    }

    /*
     * update(snapshot, options)
     *   snapshot: { power, colorMode, rgb, ct, bright, connected }
     *     power: "on"/"off"; colorMode: 1=color, 2=temperature (miio convention)
     *     rgb: int or hex string; ct: kelvin; bright: 1..100; connected: bool
     *   options: { immediate: true } snaps without tweening.
     */
    function update(snapshot, options = {}) {
        const s = snapshot || {};
        const isOn = String(s.power || "").toLowerCase() === "on";
        const connected = s.connected !== false;

        let triplet = null;
        const modeInt = Number(s.colorMode);
        if (modeInt === 1 || (s.colorMode === "color" && s.rgb !== undefined)) {
            triplet = typeof s.rgb === "string" && s.rgb.startsWith("#")
                ? rgbIntToTriplet(parseInt(s.rgb.slice(1), 16))
                : rgbIntToTriplet(s.rgb);
        }
        if (!triplet && s.ct !== undefined && s.ct !== null && Number.isFinite(Number(s.ct))) {
            triplet = kelvinToRgb(s.ct);
        }
        if (!triplet) triplet = [FALLBACK.r, FALLBACK.g, FALLBACK.b];

        let [r, g, b] = triplet;
        const bright = clamp(Number(s.bright) || 0, 0, 100);
        let intensity = isOn ? 0.15 + 0.85 * (bright / 100) : 0.05;
        if (!connected) {
            // Fade toward gray and dim when the bulb is unreachable.
            const gray = (r + g + b) / 3;
            r = r + (gray - r) * 0.6;
            g = g + (gray - g) * 0.6;
            b = b + (gray - b) * 0.6;
            intensity *= 0.35;
        }

        const target = { r, g, b, i: intensity };
        const snap = options.immediate || reducedMotion.matches || typeof window.gsap === "undefined";
        if (tween) tween.kill();
        if (snap) {
            Object.assign(live, target);
            writeVars();
            return;
        }
        tween = window.gsap.to(live, {
            ...target,
            duration: 1.2,
            ease: "power2.out",
            overwrite: true,
            onUpdate: writeVars,
        });
    }

    writeVars();

    window.LiveColor = {
        update,
        kelvinToRgb,
        kelvinGradientCSS,
        hexFromTriplet,
        reducedMotion,
    };
})();
