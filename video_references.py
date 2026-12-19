"""Choose visible Google Images results and save them as shot reference PNGs."""
from urllib.parse import urlencode

from playwright.sync_api import Error, sync_playwright

from swarm import BRAVE

GOOGLE_IMAGES = "https://www.google.com/search?"


def choose_reference(page, query, destination, used):
    page.goto(GOOGLE_IMAGES + urlencode({"udm": "2", "q": query}),
              wait_until="domcontentloaded", timeout=20_000)
    try:
        page.wait_for_function(
            """() => [...document.images].some(i => i.naturalWidth >= 140 &&
                (i.currentSrc.includes('gstatic.com/images') || i.currentSrc.startsWith('data:image/')))""",
            timeout=25_000,
        )
    except Error as error:
        if "/sorry/" in page.url or page.locator("iframe[src*='recaptcha']").count():
            raise ValueError("Google Images asked for human verification in the search window.") from error
        raise ValueError("Google Images returned no readable results.") from error

    tiles = page.locator("img").filter(visible=True)
    for tile in tiles.all()[:55]:
        candidate = tile.evaluate("""i => {
            const url = i.currentSrc;
            if (!i.alt || i.naturalWidth < 140 || i.naturalHeight < 110 ||
                !url.includes('gstatic.com/images') && !url.startsWith('data:image/')) return null;
            return {url, title: i.alt};
        }""")
        if not candidate or candidate["url"] in used:
            continue
        try:
            tile.click(timeout=4000)
        except Error:
            continue
        # Google normally opens a side preview. Wait for the visible large source image.
        preview = page.locator("img.sFlh5c, img.iPVvYb").filter(visible=True)
        try:
            preview.first.wait_for(timeout=2500)
        except Error:
            pass
        for image in preview.all()[:5]:
            source = image.evaluate("""i => i.complete && i.naturalWidth >= 256 &&
                i.naturalHeight >= 256 && /^https?:/.test(i.currentSrc) ? i.currentSrc : null""")
            if not source or source in used:
                continue
            image.screenshot(path=str(destination), timeout=5000)
            return {"path": str(destination), "source": source, "title": candidate["title"],
                    "query": query, "provider": "Google Images"}
        # If only a preview thumbnail is available, use it only at usable resolution.
        if tile.evaluate("i => i.naturalWidth >= 240 && i.naturalHeight >= 200"):
            tile.screenshot(path=str(destination), timeout=5000)
            return {"path": str(destination), "source": candidate["url"], "title": candidate["title"],
                    "query": query, "provider": "Google Images"}
    return None


def find_reference(query, destination, used=()):
    try:
        with sync_playwright() as playwright:
            options = {"executable_path": str(BRAVE)} if BRAVE.is_file() else {"channel": "chrome"}
            browser = playwright.chromium.launch(headless=False, **options)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                return choose_reference(page, query, destination, used)
            finally:
                browser.close()
    except Error as error:
        raise ValueError(f"Google Images browser failed: {str(error).splitlines()[0]}") from error
