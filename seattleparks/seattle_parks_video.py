"""Render a short video of seattle_parks_map.html for one park.

The video opens centred on the given park's pop-up (not its marker, which sits
just below it) with the pop-up open, in a
slightly magnified view of the map that settles to full size, then zooms out
smoothly (continuous fractional zoom, not Leaflet's discrete zoom levels) while
the pop-up fades, until every marker is on screen, and holds on that final
view. The settle-to-full-size and the zoom-out are one continuous motion: their
speeds and their zoom pivot (a fixed screen point, not the park) match where
they meet. The map's overlays (title/progress box,
visited legend, zoom and location buttons) are hidden; the OpenStreetMap
attribution is kept, since the tile licence requires it.

The park is looked up as a (name, city) pair in the same park list the map is
rendered from (seattle_parks.csv + the missing-data backup CSV). Same-name,
same-city entries within DUPLICATE_DISTANCE_M of each other are one park (the
same rule the fetch pipeline uses) and are collapsed; if distinct parks still
share the pair, pass --address to pick one.

Frames are captured one at a time from headless Chrome (so timing is exact, not
real-time) and piped to ffmpeg. Run via uv, like the rest of this project:

    uv run --with playwright --with imageio-ffmpeg --with requests --with tqdm \\
        seattle_parks_video.py "Gas Works Park" Seattle

Needs Google Chrome installed (else run `uv run --with playwright playwright
install chromium` once) and network access for the OSM tiles and CDN scripts.
"""
from __future__ import annotations

import argparse
import difflib
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tqdm import tqdm

from seattle_parks_constants import DUPLICATE_DISTANCE_M, MAP_PATH
from seattle_parks_helpers import apply_backup_data, distance_m, load_parks_from_csv, normalise_name

START_ZOOM = 19  # capped at the map's max zoom (19) in SETUP_JS
FIT_PADDING_PX = 60  # margin around the outermost markers in the final view

# Hide the overlays (every position:fixed box, plus Leaflet's top-left zoom and
# locate controls) and kill CSS transitions so each captured frame is exact.
PAGE_CSS = """
body > div[style*="fixed"], .leaflet-top.leaflet-left { display: none !important; }
* { transition: none !important; animation: none !important; }
"""

SETUP_JS = """
({lat, lon, startZoom, introScale, padding, css}) => {
    const style = document.createElement("style");
    style.textContent = css;
    document.head.appendChild(style);

    const mapKey = Object.keys(window).find((k) => k.startsWith("map_") && window[k] instanceof L.Map);
    const map = window[mapKey];
    map.options.zoomSnap = 0;
    map._fadeAnimated = false;

    const markers = [];
    map.eachLayer((layer) => {
        if (layer instanceof L.CircleMarker) markers.push(layer);
    });
    const target = markers.find((m) => {
        const ll = m.getLatLng();
        return Math.abs(ll.lat - lat) < 1e-7 && Math.abs(ll.lng - lon) < 1e-7;
    });
    if (!target) return {error: "no marker at the park's coordinates; regenerate the map first"};

    const bounds = L.latLngBounds(markers.map((m) => m.getLatLng()));
    const endZoom = map.getBoundsZoom(bounds, false, L.point(padding, padding));
    const endCentre = bounds.getCenter();

    // Leaflet silently clamps setView to the map's max zoom, so a higher start
    // would leave the camera frozen at the max until the zoom drops below it.
    const effectiveStartZoom = Math.min(startZoom, map.getMaxZoom());
    target.getPopup().options.autoPan = false;
    map.setView(target.getLatLng(), effectiveStartZoom, {animate: false});
    target.openPopup();

    // The opening is centred on the pop-up's box, not the marker: measure the
    // box's centre relative to the marker in the full-size view (screen px) and
    // convert that to zoom-0 world px, so it replaces the park as the anchor.
    const container = map.getContainer().getBoundingClientRect();
    const popupEl = target.getPopup().getElement();
    const popupBox = popupEl.querySelector(".leaflet-popup-content-wrapper").getBoundingClientRect();
    // The pointer tip hangs below the box and counts as part of the tooltip.
    const tipBottom = popupEl.querySelector(".leaflet-popup-tip").getBoundingClientRect().bottom;
    const markerScreen = map.latLngToContainerPoint(target.getLatLng());
    const popupOffset = {
        x: popupBox.left + popupBox.width / 2 - container.left - markerScreen.x,
        y: (popupBox.top + tipBottom) / 2 - container.top - markerScreen.y,
    };
    const markerPx = map.project(target.getLatLng(), 0);
    const inv0Anchor = 1 / Math.pow(2, effectiveStartZoom);
    const parkPx = L.point(markerPx.x + popupOffset.x * inv0Anchor, markerPx.y + popupOffset.y * inv0Anchor);
    const endPx = map.project(endCentre, 0);

    // The whole video is one camera zoom about a single fixed screen point
    // (the pivot): the magnified opening, the settle, and the zoom-out. The
    // opening frame is the full-size view at startZoom magnified by introScale,
    // with the park at screen centre. Working backwards from that, with
    //   f = pivot offset from screen centre, in screen px,
    //   C0 = world centre of the full-size view (zoom-0 px),
    // the park sits at centre + f * (1 - 1/introScale) in the full-size view,
    // so C0 = park - f * (1 - 1/introScale) * inv0; and the zoom-out centre
    // path C(z) = C0 + (end - C0) * (inv0 - inv) / (inv0 - inv1) holds the
    // pivot fixed when f = (end - C0) / (inv0 - inv1). Solving both:
    //   f = (end - park) / (inv0 / introScale - inv1).
    // The park then moves one way, at a continuous speed, from the first frame.
    const inv0 = 1 / Math.pow(2, effectiveStartZoom);
    const inv1 = 1 / Math.pow(2, endZoom);
    const size = map.getSize();
    const denom = inv0 / introScale - inv1;
    // denom is negative in practice (the final view is far more zoomed out than
    // the start), so only guard against zero.
    const f = Math.abs(denom) > 1e-15
        ? {x: (endPx.x - parkPx.x) / denom, y: (endPx.y - parkPx.y) / denom}
        : {x: 0, y: 0};
    const pivot = {x: size.x / 2 + f.x, y: size.y / 2 + f.y};
    const shrink = (1 - 1 / introScale) * inv0;
    const startPx = L.point(parkPx.x - f.x * shrink, parkPx.y - f.y * shrink);
    // reset: with an unchanged zoom, setView would otherwise pan the map pane
    // by an offset instead of re-laying out the tiles, shifting the intro's pivot.
    map.setView(map.unproject(startPx, 0), effectiveStartZoom, {animate: false, reset: true});

    window.__video = {
        map, target, startZoom: effectiveStartZoom, endZoom, startPx, endPx, pivot,
    };
    return {markerCount: markers.length, startZoom: effectiveStartZoom, endZoom};
}
"""

# progress is the 0..1 map zoom progress (-1 leaves the view alone); introScale > 1
# magnifies the already-rendered map pane about the zoom pivot instead; popupOpacity < 0 leaves the pop-up alone.
FRAME_JS = """
async ({progress, popupOpacity, introScale}) => {
    const v = window.__video;
    const popup = v.target.getPopup();
    const pane = v.map.getPane("mapPane");
    if (introScale > 1) {
        // The individual `scale` property composes after Leaflet's own inline
        // translate `transform`, so the origin is in container coordinates. It
        // is the same screen point the zoom-out below holds fixed.
        // Origin is relative to the pane, which may itself be offset from the container.
        const offset = L.DomUtil.getPosition(pane) || L.point(0, 0);
        pane.style.transformOrigin = `${v.pivot.x - offset.x}px ${v.pivot.y - offset.y}px`;
        pane.style.scale = introScale;
    } else {
        pane.style.scale = "";
    }
    if (popupOpacity >= 0) {
        if (popupOpacity === 0) {
            v.map.closePopup();
        } else if (popup.getElement()) {
            popup.getElement().style.opacity = popupOpacity;
        }
    }
    if (progress >= 0) {
        // Zooming about a fixed screen point: the centre moves along the line
        // from the park to the final centre in proportion to 1/scale, so the
        // park drifts across the screen exactly as a real camera zoom would.
        const zoom = v.startZoom + (v.endZoom - v.startZoom) * progress;
        const inv0 = 1 / Math.pow(2, v.startZoom);
        const inv1 = 1 / Math.pow(2, v.endZoom);
        const inv = 1 / Math.pow(2, zoom);
        const k = inv0 === inv1 ? 1 : (inv0 - inv) / (inv0 - inv1);
        const x = v.startPx.x + (v.endPx.x - v.startPx.x) * k;
        const y = v.startPx.y + (v.endPx.y - v.startPx.y) * k;
        const centre = v.map.unproject(L.point(x, y), 0);
        v.map.setView(centre, zoom, {animate: false});
    }
    const raf = () => new Promise((resolve) => requestAnimationFrame(resolve));
    const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
    await raf();
    // Wait for every tile to finish (a failed tile counts as complete, so this ends).
    const pending = () => Array.from(document.querySelectorAll("img.leaflet-tile")).some((t) => !t.complete);
    while (pending()) await sleep(20);
    await raf();
}
"""


def hermite(p0: float, p1: float, m0: float, m1: float, duration: float, tau: float) -> float:
    """Quintic Hermite interpolation from p0 to p1 over `duration` seconds, with
    start/end velocities m0/m1 (units per second) and zero acceleration at both
    ends; tau is the 0..1 time fraction. Zero end accelerations let two segments
    join with continuous position, velocity and acceleration."""
    tau2 = tau * tau
    tau3 = tau2 * tau
    tau4 = tau3 * tau
    tau5 = tau4 * tau
    blend = 10 * tau3 - 15 * tau4 + 6 * tau5
    v0_basis = tau - 6 * tau3 + 8 * tau4 - 3 * tau5
    v1_basis = -4 * tau3 + 7 * tau4 - 3 * tau5
    return p0 * (1 - blend) + p1 * blend + duration * (m0 * v0_basis + m1 * v1_basis)


def plan_zoom(
    intro_levels: float, zoom_levels: float, intro_frames: int, zoom_frames: int, fps: int
) -> tuple[list[float], list[float]]:
    """Camera position, in zoom levels zoomed out from the opening map view, for
    each frame: negative is magnified (the intro, via image scaling), positive is
    a real map zoom-out. Returns (intro positions, zoom positions); the zoom list
    starts at 0 (full size) and ends at zoom_levels. Both phases are one curve:
    each starts or ends at rest, and they meet at a shared junction velocity
    (1.5x the slower phase's average speed, which keeps both quintics monotonic)
    with zero acceleration on both sides, so position, speed and acceleration
    are all continuous where image scaling hands over to map zoom."""
    intro_s = intro_frames / fps
    zoom_s = zoom_frames / fps
    slope_in = intro_levels / intro_s if intro_s else 0.0
    slope_out = zoom_levels / zoom_s if zoom_s else 0.0
    junction = 1.5 * min(slope_in, slope_out) if intro_frames else 0.0

    intro = []
    for i in range(intro_frames):
        tau = i / intro_frames
        position = hermite(-intro_levels, 0.0, 0.0, junction, intro_s, tau)
        intro.append(position)
    zoom = []
    for i in range(zoom_frames + 1):
        tau = i / zoom_frames
        position = hermite(0.0, zoom_levels, junction, 0.0, zoom_s, tau)
        zoom.append(position)
    return intro, zoom


def find_park(name: str, city: str, address: str | None) -> dict:
    """Look up the park among the parks the map renders, collapsing duplicates."""
    csv_parks = load_parks_from_csv()
    parks = apply_backup_data(csv_parks)
    want_name = normalise_name(name).casefold()
    want_city = city.casefold()
    matches = [p for p in parks if p["name"].casefold() == want_name and p["city"].casefold() == want_city]

    if not matches:
        city_parks = [p["name"] for p in parks if p["city"].casefold() == want_city]
        pool = city_parks or [p["name"] for p in parks]
        normalised_name = normalise_name(name)
        close = difflib.get_close_matches(normalised_name, pool, n=5, cutoff=0.5)
        hint = f" Did you mean: {', '.join(close)}?" if close else ""
        sys.exit(f"No park named {name!r} in {city!r}.{hint}")

    if address:
        needle = address.casefold()
        matches = [p for p in matches if needle in p["address"].casefold()]
        if not matches:
            sys.exit(f"No {name!r} in {city!r} has an address containing {address!r}")

    distinct: list[dict] = []
    for p in matches:
        near_duplicates = (distance_m(p, q) <= DUPLICATE_DISTANCE_M for q in distinct)
        if not any(near_duplicates):
            distinct.append(p)
    distinct_count = len(distinct)
    if distinct_count > 1:
        lines = "\n".join(f"  {p['address'] or '(no address)'}  ({p['latitude']}, {p['longitude']})" for p in distinct)
        sys.exit(f"{distinct_count} different parks are named {name!r} in {city!r}; pick one with --address:\n{lines}")
    return distinct[0]


def describe_arguments(park: dict, args: argparse.Namespace) -> str:
    """The arguments that produced the video, defaults included, as one line."""
    parts = [f"name={park['name']!r}", f"city={park['city']!r}"]
    if args.address:
        parts.append(f"address={args.address!r}")
    parts += [
        f"width={args.width}", f"height={args.height}", f"fps={args.fps}",
        f"hold={args.hold}", f"intro_scale={args.intro_scale}", f"fade={args.fade}",
        f"zoom_seconds={args.zoom_seconds}", f"end_hold={args.end_hold}",
    ]  # fmt: skip
    return "seattle_parks_video.py " + " ".join(parts)


def start_encoder(output: Path, fps: int, comment: str) -> subprocess.Popen:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg, "-y", "-loglevel", "error",
        "-f", "image2pipe", "-framerate", str(fps), "-i", "-",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18", "-movflags", "+faststart",
        "-metadata", f"comment={comment}",
        str(output),
    ]  # fmt: skip
    encoder = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    return encoder


def launch_browser(playwright):
    try:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
    except Exception as chrome_error:
        try:
            browser = playwright.chromium.launch(headless=True)
        except Exception:
            sys.exit(
                f"Could not launch Chrome ({chrome_error}).\n"
                "Install Google Chrome, or run: uv run --with playwright playwright install chromium"
            )
    return browser


def render(park: dict, args: argparse.Namespace, output: Path) -> None:
    from playwright.sync_api import sync_playwright

    fps = args.fps
    hold_frames = round(args.hold * fps)
    zoom_frames = round(args.zoom_seconds * fps)
    # The fade runs during the first part of the zoom, so it can't outlast it.
    requested_fade_frames = round(args.fade * fps)
    fade_frames = min(requested_fade_frames, zoom_frames)
    end_hold_frames = round(args.end_hold * fps)
    total = hold_frames + zoom_frames + max(end_hold_frames, 1)
    map_url = Path(MAP_PATH).resolve().as_uri()

    comment = describe_arguments(park, args)
    encoder = start_encoder(output, fps, comment)
    encoder_stdin = encoder.stdin
    assert encoder_stdin is not None  # start_encoder opens it with stdin=PIPE

    def capture(page, progress: float, popup_opacity: float, intro_scale: float = 0.0) -> None:
        params = {"progress": progress, "popupOpacity": popup_opacity, "introScale": intro_scale}
        page.evaluate(FRAME_JS, params)
        png = page.screenshot(type="png")
        encoder_stdin.write(png)

    with sync_playwright() as pw:
        browser = launch_browser(pw)
        page = browser.new_page(viewport={"width": args.width, "height": args.height})
        page.goto(map_url, wait_until="load")
        page.wait_for_function("Object.keys(window).some(k => k.startsWith('map_') && window[k] instanceof L.Map)")
        setup_intro_scale = max(args.intro_scale, 1.0)
        setup_params = {
            "lat": park["latitude"], "lon": park["longitude"], "startZoom": START_ZOOM,
            "introScale": setup_intro_scale, "padding": FIT_PADDING_PX, "css": PAGE_CSS,
        }  # fmt: skip
        info = page.evaluate(SETUP_JS, setup_params)
        if "error" in info:
            browser.close()
            encoder.kill()
            sys.exit(info["error"])
        print(f"{info['markerCount']} markers; final zoom {info['endZoom']:.2f}; {total} frames at {fps} fps")

        zoom_levels = info["startZoom"] - info["endZoom"]
        intro_levels = math.log2(args.intro_scale)
        intro_positions, zoom_positions = plan_zoom(intro_levels, zoom_levels, hold_frames, zoom_frames, fps)

        # Opening: the map starts magnified and settles to full size, pop-up open.
        for position in tqdm(intro_positions):
            intro_scale = 2 ** -position
            capture(page, -1, -1, intro_scale)
        # Zoom out, fading the pop-up over the first fade_frames of it.
        zoom_progress_bar = tqdm(zoom_positions)
        for i, position in enumerate(zoom_progress_bar):
            progress = position / zoom_levels if zoom_levels else 1.0
            opacity = max(0.0, 1 - i / fade_frames) if fade_frames else 0.0
            capture(page, progress, opacity)
        # Closing hold: the final frame again. The last zoom frame above already
        # shows the final view, so it counts as the hold's first frame.
        png = page.screenshot(type="png")
        extra_hold_frames = max(end_hold_frames - 1, 0)
        extra_hold_range = range(extra_hold_frames)
        for _ in tqdm(extra_hold_range):
            encoder_stdin.write(png)
        browser.close()

    encoder_stdin.close()
    code = encoder.wait()
    if code != 0:
        sys.exit(f"ffmpeg failed with exit code {code}")
    print(f"Wrote {output}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("name", help="Park name, e.g. 'Gas Works Park' (case-insensitive)")
    parser.add_argument("city", help="City, e.g. Seattle (case-insensitive)")
    parser.add_argument("--address", help="Substring of the address, to pick between distinct same-named parks")
    parser.add_argument("-o", "--output", type=Path, help="Output .mp4 (default: seattle_parks.mp4)")
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--hold", type=float, default=2.0, help="Seconds the opening magnified view takes to settle to full size")
    parser.add_argument("--intro-scale", type=float, default=1.25, help="Magnification of the opening view (1 = none: a plain hold)")
    parser.add_argument("--fade", type=float, default=1.0, help="Seconds for the pop-up to fade out, starting as the zoom-out begins (capped at --zoom-seconds)")
    parser.add_argument("--zoom-seconds", type=float, default=7.0, help="Seconds spent zooming out")
    parser.add_argument("--end-hold", type=float, default=1.0, help="Seconds to hold the final view")
    args = parser.parse_args()

    if args.width % 2 or args.height % 2:
        sys.exit("--width and --height must be even (required by yuv420p H.264)")

    # Resolve the output path before chdir-ing: the project's own paths are
    # relative to this script's directory, but the video belongs where the user ran it.
    launch_dir = Path.cwd()
    output = args.output.resolve() if args.output else None
    script_dir = Path(__file__).resolve().parent
    os.chdir(script_dir)
    if not Path(MAP_PATH).exists():
        sys.exit(f"{MAP_PATH} not found; run seattle_parks_update.sh first")

    park = find_park(args.name, args.city, args.address)
    print(f"Park: {park['name']} - {park['address']}, {park['city']} ({park['latitude']}, {park['longitude']})")

    if output is None:
        output = launch_dir / "seattle_parks.mp4"
    render(park, args, output)


if __name__ == "__main__":
    main()
