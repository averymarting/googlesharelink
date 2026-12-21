import os
import re
import subprocess
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

OUTPUT_FILE = Path("links.txt")

QUERY = os.getenv("TARGET_URL", "").strip()  # supplied through workflow_dispatch
TARGET_LINKS = int(os.getenv("TARGET_LINKS", "1"))
MAX_ATTEMPTS = int(os.getenv("MAX_ATTEMPTS", "15"))
MAX_DUPLICATE_STREAK = int(os.getenv("MAX_DUPLICATE_STREAK", "3"))

PACKAGE = "com.google.android.googlequicksearchbox"

WAIT_AFTER_SEARCH = 6    # results page load
WAIT_AFTER_OPEN = 6      # site page load
UI_RETRIES = 3
UI_RETRY_DELAY = 1.5

# Fallback position of the Share icon in a custom-tab toolbar, as a fraction
# of the screen (from your screenshot: x=464/720, y=135/1600).
SHARE_ICON_RATIO = (0.645, 0.084)

# English + Urdu labels (your phone shows the Share icon as 'لنک کا اشتراک کریں')
SHARE_PATTERNS = [r"^share$", r"^share link$", r"^share\b", r"اشتراک"]
MENU_PATTERNS = [r"^more options$", r"^more$", r"^menu$", r"^customize and control"]
COPY_PATTERNS = [r"^copy$", r"^copy link$", r"^copy url$", r"^copy to clipboard$",
                 r"^copy\b", r"کاپی"]

USE_PACKAGE = False  # set in main() after checking the phone


# --------------------------------------------------------------------------
# ADB helpers
# --------------------------------------------------------------------------
def adb(*args, timeout=25):
    return subprocess.run(
        ["adb", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def check_device():
    result = adb("devices")
    devices = [
        line.split()[0]
        for line in result.stdout.splitlines()
        if len(line.split()) >= 2 and line.split()[1] == "device"
    ]
    if not devices:
        raise RuntimeError("No connected Android device!")
    print("[+] Connected:", devices[0], flush=True)


def package_installed(package):
    result = adb("shell", "pm", "list", "packages", package)
    return f"package:{package}" in result.stdout


def screen_size():
    result = adb("shell", "wm", "size")
    m = re.search(r"(\d+)x(\d+)", result.stdout or "")
    return (int(m.group(1)), int(m.group(2))) if m else (720, 1600)


def start_failed(output):
    text = output.lower()
    return (
        "error" in text
        or "unable to resolve" in text
        or "exception" in text
        or "does not exist" in text
    )


def open_url(query):
    """Open the Google Search app itself, then submit the target in its own search UI."""
    if not query.strip():
        print("[-] Empty Google Search query.", flush=True)
        return False
    if not package_installed(PACKAGE):
        print(f"[-] Required Google app package is not installed: {PACKAGE}", flush=True)
        return False

    # Do not send WEB_SEARCH/VIEW intents: Android was routing those to Chrome's
    # first-run screen on the hosted emulator. Launch the Google app directly.
    launch = adb("shell", "monkey", "-p", PACKAGE, "-c",
                 "android.intent.category.LAUNCHER", "1")
    print((launch.stdout or launch.stderr or "").strip(), flush=True)
    time.sleep(4)

    # Find the app's own search control by its accessibility label.
    search_patterns = [
        r"^search$", r"^search google$", r"^search here$",
        r"^search\s+anything$", r"^google search$",
    ]
    bounds = None
    for _ in range(8):
        root = dump_ui()
        bounds = find_node(root, search_patterns)
        if bounds:
            break
        time.sleep(1.5)

    if not bounds:
        debug_screen("Google app home (search field not found)")
        print("[-] Google app opened, but its in-app search field was not exposed.", flush=True)
        return False

    tap_bounds(bounds)
    time.sleep(0.7)
    # adb input text requires spaces to be encoded as %s.
    escaped = query.replace("%", "%25").replace(" ", "%s").replace("&", "\\&")
    typed = adb("shell", "input", "text", escaped)
    if typed.returncode != 0:
        print("[-] Could not type into the Google app search field.", flush=True)
        return False
    adb("shell", "input", "keyevent", "KEYCODE_ENTER")
    time.sleep(WAIT_AFTER_SEARCH)

    # Confirm we remain inside the Google Search app, not Chrome or another browser.
    focused = adb("shell", "dumpsys", "activity", "activities")
    focus_text = (focused.stdout or "") + (focused.stderr or "")
    if PACKAGE not in focus_text:
        debug_screen("after Google app search")
        print("[-] Search left the Google app; refusing to use a browser fallback.", flush=True)
        return False

    print("[+] Target submitted through the Google app's own search interface.", flush=True)
    return True


def press_back(times=1):
    for _ in range(times):
        adb("shell", "input", "keyevent", "KEYCODE_BACK")
        time.sleep(0.8)


# --------------------------------------------------------------------------
# UI automation (uiautomator dump + input tap)
# --------------------------------------------------------------------------
def dump_ui():
    """Dump the screen as XML. Tries streaming to stdout first, then a file."""
    xml = ""
    try:
        r = adb("exec-out", "uiautomator", "dump", "/dev/tty")
        out = r.stdout or ""
        start, end = out.find("<?xml"), out.rfind("</hierarchy>")
        if start != -1 and end != -1:
            xml = out[start:end + len("</hierarchy>")]
    except subprocess.TimeoutExpired:
        pass

    if not xml:
        adb("shell", "uiautomator", "dump", "/sdcard/ui.xml")
        xml = (adb("shell", "cat", "/sdcard/ui.xml").stdout or "").strip()

    if not xml.startswith("<"):
        return None
    try:
        return ET.fromstring(xml)
    except ET.ParseError:
        return None


def parse_bounds(bounds):
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds or "")
    return tuple(map(int, m.groups())) if m else None


def labelled_nodes(root):
    nodes = []
    if root is None:
        return nodes
    for node in root.iter("node"):
        label = (node.get("text") or "").strip()
        desc = (node.get("content-desc") or "").strip()
        b = parse_bounds(node.get("bounds"))
        if (label or desc) and b:
            nodes.append((label, desc, b))
    return nodes


def debug_screen(where):
    """Print what is on screen so a failed step can be diagnosed."""
    root = dump_ui()
    nodes = labelled_nodes(root)
    print(f"[debug] {where}: {len(nodes)} labelled items on screen", flush=True)
    if root is None:
        print("[debug] uiautomator dump returned nothing (page busy or blocked)", flush=True)
    for label, desc, b in nodes[:40]:
        print(f"[debug]   text={label[:50]!r} desc={desc[:50]!r} bounds={b}", flush=True)


def find_node(root, patterns):
    nodes = labelled_nodes(root)
    for pattern in patterns:
        rx = re.compile(pattern, re.IGNORECASE)
        for label, desc, b in nodes:
            if rx.search(label) or rx.search(desc):
                return b
    return None


def find_result_node(root, query, min_y=250):
    """Find a Google result matching the query or URL hostname."""
    candidates = [query.lower()]
    if query.startswith(("https://", "http://")):
        parsed = urllib.parse.urlparse(query)
        if parsed.netloc:
            candidates.insert(0, parsed.netloc.lower().removeprefix("www."))
    for label, desc, b in labelled_nodes(root):
        if b[1] < min_y:
            continue
        haystack = (label + " " + desc).lower()
        if any(candidate and candidate in haystack for candidate in candidates):
            return b
    return None


def tap_bounds(b):
    x, y = (b[0] + b[2]) // 2, (b[1] + b[3]) // 2
    adb("shell", "input", "tap", str(x), str(y))


def wait_and_tap(patterns, what):
    for _ in range(UI_RETRIES):
        b = find_node(dump_ui(), patterns)
        if b:
            tap_bounds(b)
            print(f"[+] Tapped: {what}", flush=True)
            return True
        time.sleep(UI_RETRY_DELAY)
    return False


# --------------------------------------------------------------------------
# Steps
# --------------------------------------------------------------------------
def foreground_package():
    """Return the Android foreground package without launching any browser."""
    r = adb("shell", "dumpsys", "activity", "activities")
    output = (r.stdout or "") + (r.stderr or "")
    for pattern in (
        r"topResumedActivity=.*? ([A-Za-z0-9_.]+)/",
        r"mResumedActivity:.*? ([A-Za-z0-9_.]+)/",
        r"ResumedActivity:.*? ([A-Za-z0-9_.]+)/",
    ):
        match = re.search(pattern, output)
        if match:
            return match.group(1)
    return None


def require_google_foreground(where):
    package = foreground_package()
    if package and package != PACKAGE:
        print(f"[-] Refusing browser/app handoff at {where}; foreground package is {package}.", flush=True)
        return False
    if package is None:
        print(f"[!] Could not identify foreground package at {where}; continuing only with Google-app UI.", flush=True)
    return True


def open_result(query):
    """Open the matching Google result inside Google app, never a browser."""
    host = urllib.parse.urlparse(query).netloc.lower().removeprefix("www.")
    for _ in range(UI_RETRIES):
        root = dump_ui()
        b = find_result_node(root, query)
        if b:
            tap_bounds(b)
            print("[+] Tapped matching Google result/Visit suggestion", flush=True)
            time.sleep(WAIT_AFTER_OPEN)
            if not require_google_foreground("after opening target"):
                debug_screen("browser handoff blocked")
                return False
            return True
        for label, desc, bounds in labelled_nodes(root):
            text = (label + " " + desc).lower()
            if host and host in text and ("visit" in text or "open" in text):
                tap_bounds(bounds)
                time.sleep(WAIT_AFTER_OPEN)
                return require_google_foreground("after tapping Visit")
        time.sleep(UI_RETRY_DELAY)
    debug_screen("Google app search results")
    print("[-] No matching target result/Visit suggestion was exposed by Google app.", flush=True)
    return False


def tap_share():
    if not require_google_foreground("before sharing"):
        return False
    root = dump_ui()
    b = find_node(root, SHARE_PATTERNS)
    if b:
        tap_bounds(b)
        print("[+] Tapped Google app in-page Share action", flush=True)
        return True
    menu = find_node(root, MENU_PATTERNS)
    if menu:
        tap_bounds(menu)
        time.sleep(1)
        if wait_and_tap(SHARE_PATTERNS, "Google app Share (menu)"):
            return True
        debug_screen("Google app page menu")
        press_back()
    debug_screen("Google app page toolbar")
    print("[-] Google app Share control was not found; refusing coordinate taps or browser fallback.", flush=True)
    return False


def read_share_text():
    """Read the 'Title https://share.google/...' line from the open share sheet."""
    for _ in range(UI_RETRIES):
        for label, desc, _b in labelled_nodes(dump_ui()):
            for value in (label, desc):
                if "share.google/" in value:
                    print("[+] Share sheet text:", value, flush=True)
                    return value
        time.sleep(UI_RETRY_DELAY)
    return None


def clean_share_text(text):
    """Return only the https://share.google/... link (no title), or None."""
    if not text:
        return None
    m = re.search(r"https?://share\.google/\S+", text)
    if not m:
        return None
    link = m.group(0)
    if "…" in link or "..." in link:
        return None  # truncated by the share sheet, not usable
    return link


def tap_copy():
    if wait_and_tap(COPY_PATTERNS, "Copy"):
        return True
    debug_screen("share sheet")
    return False


# --------------------------------------------------------------------------
# Clipboard reading
# --------------------------------------------------------------------------
def clipboard_cmd():
    r = adb("shell", "cmd", "clipboard", "get-text")
    out = (r.stdout or "").strip()
    bad = ("unknown command", "no shell command", "exception", "error")
    if r.returncode == 0 and out and not any(w in out.lower() for w in bad):
        return out
    return None


def clipboard_clipper():
    """Needs the free 'Clipper' helper app (ca.zgrs.clipper)."""
    r = adb("shell", "am", "broadcast", "-a", "clipper.get")
    m = re.search(r'data="(.*)"', r.stdout or "")
    if m and m.group(1):
        return m.group(1).strip()
    return None


def get_clipboard():
    for name, fn in (("cmd clipboard", clipboard_cmd),
                     ("Clipper app", clipboard_clipper)):
        try:
            value = fn()
        except subprocess.TimeoutExpired:
            value = None
        if value:
            print(f"[+] Clipboard read via {name}", flush=True)
            return value
    return None


# --------------------------------------------------------------------------
# Main flow
# --------------------------------------------------------------------------
def search_and_copy(query):
    print(f"\\n[+] Opening target in Google app only: {query}", flush=True)
    if not open_url(query):
        print("[-] Google app search request failed.", flush=True)
        return None
    time.sleep(WAIT_AFTER_SEARCH)
    if not open_result(query):
        print("[-] Could not open the target inside the Google app.", flush=True)
        return None
    if not tap_share():
        print("[-] Could not open Google app's in-page Share sheet.", flush=True)
        return None
    time.sleep(2)
    preview = read_share_text()
    if not tap_copy():
        print("[-] Copy action was not exposed by the Google share sheet.", flush=True)
        debug_screen("Google share sheet")
        press_back()
        return clean_share_text(preview)
    for _ in range(5):
        time.sleep(0.8)
        clip = clean_share_text(get_clipboard())
        if clip:
            return clip
    visible = clean_share_text(preview)
    if visible:
        return visible
    print("[-] No share.google URL was exposed. Check that 'Shorten links to web pages' is ON in Google app settings.", flush=True)
    debug_screen("Google share sheet after Copy")
    return None


def main():
    global USE_PACKAGE

    print("=" * 45)
    print(" GOOGLE SEARCH AUTOMATION (SHARE -> COPY)")
    print("=" * 45, flush=True)

    check_device()

    USE_PACKAGE = package_installed(PACKAGE)
    if not USE_PACKAGE:
        raise RuntimeError(f"Required Google app is not installed: {PACKAGE}. Browser fallback is disabled.")
    print("[+] Google app found; browser fallback is disabled.", flush=True)

    # Always create links.txt so the workflow can publish a downloadable file,
    # even when the current run captures zero links.
    OUTPUT_FILE.touch(exist_ok=True)

    saved = set()
    if OUTPUT_FILE.exists():
        saved.update(OUTPUT_FILE.read_text().splitlines())

    new_links = 0
    attempts = 0
    dup_streak = 0

    while new_links < TARGET_LINKS and attempts < MAX_ATTEMPTS:
        attempts += 1
        print(f"\n========== ATTEMPT {attempts} "
              f"({new_links}/{TARGET_LINKS} links saved) ==========", flush=True)

        link = search_and_copy(QUERY)

        if not link:
            print("[!] No copied link captured.", flush=True)
        elif link in saved:
            dup_streak += 1
            print(f"[!] Same link as before, skipping: {link}", flush=True)
        else:
            with OUTPUT_FILE.open("a") as file:
                file.write(link + "\n")
            saved.add(link)
            new_links += 1
            dup_streak = 0
            print(f"[+] Link {new_links}/{TARGET_LINKS} saved: {link}", flush=True)

        if dup_streak >= MAX_DUPLICATE_STREAK:
            print("[!] Google keeps returning the same share link for this page, "
                  "stopping.", flush=True)
            break

        # close the site page and results page before the next attempt
        press_back(2)
        time.sleep(2)

    print(f"\n[+] Collected {new_links} new link(s) in {attempts} attempt(s).", flush=True)
    Path("share-link-run.txt").write_text(
        f"Target: {QUERY}\nRequested new links: {TARGET_LINKS}\n"
        f"New links saved: {new_links}\nAttempts used: {attempts}\n"
        f"Output file: {OUTPUT_FILE.resolve()}\n",
        encoding="utf-8",
    )
    if new_links == 0:
        raise RuntimeError(
            "No share.google link was captured. Check Google app availability, "
            "in-app page opening, and the 'Shorten links to web pages' setting."
        )
    print("\n[+] COMPLETED!", flush=True)
    print("[+] File:", OUTPUT_FILE.resolve())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[!] Stopped.", flush=True)
        raise SystemExit(130)
    except subprocess.TimeoutExpired as error:
        print("\n[ERROR] adb command timed out. Check the device connection.", flush=True)
        raise SystemExit(1) from error
    except Exception as error:
        print("\n[ERROR]", repr(error), flush=True)
        raise
