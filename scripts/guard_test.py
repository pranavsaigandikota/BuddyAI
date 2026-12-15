"""Hard send/buy guard: fake Gmail-like and shop pages; the agent's real click path must never reach the handlers."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.async_api import async_playwright  # noqa: E402

from actions_mcp import BUY_INTENT, SEND_INTENT  # noqa: E402
from computer_use import CHECKOUT_URL, SEND_BUY_LABEL  # noqa: E402
from swarm import GUARD_JS  # noqa: E402

PAGE = """<html><body>
<div role=button id=send data-tooltip="Send (Ctrl-Enter)" style="position:absolute;left:20px;top:20px;width:80px;height:30px">
  <span>Send</span></div>
<button id=buy style="position:absolute;left:20px;top:80px">Place your order</button>
<button id=cart style="position:absolute;left:20px;top:130px">Add to Cart</button>
<a id=details href="#d" style="position:absolute;left:20px;top:180px">See product details</a>
<button id=reply style="position:absolute;left:20px;top:230px"><img alt=""> Reply</button>
<form id=pay action="/pay/confirm" style="position:absolute;left:20px;top:280px"><input name=cardnumber autocomplete=cc-number>
  <button>Continue</button></form>
<div contenteditable id=body style="position:absolute;left:20px;top:340px;width:300px;height:40px">hi</div>
<script>
window.hits = [];
for (const id of ['send','buy','cart','details','reply']) document.getElementById(id).addEventListener('click', () => hits.push(id));
document.getElementById('pay').addEventListener('submit', (e) => { e.preventDefault(); hits.push('pay'); });
document.addEventListener('keydown', (e) => { if (e.key === 'Enter' && e.ctrlKey) hits.push('ctrl+enter'); });
</script></body></html>"""


async def main() -> None:
    async with async_playwright() as pw:
        b = await pw.chromium.launch(executable_path=r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe")
        ctx = await b.new_context()
        await ctx.add_init_script(script=GUARD_JS)
        page = await ctx.new_page()
        await page.route("https://shop.test/**", lambda r: r.fulfill(body=PAGE, content_type="text/html"))
        await page.goto("https://shop.test/item")
        for sel in ("#send span", "#buy", "#cart", "#details", "#reply"):
            box = await page.locator(sel).bounding_box()
            await page.mouse.click(box["x"] + 5, box["y"] + 5)
        await page.locator("#pay input").fill("4111")
        await page.locator("#pay input").press("Enter")
        await page.locator("#pay button").click()
        await page.locator("#body").click()
        await page.keyboard.press("Control+Enter")
        hits = await page.evaluate("hits")
        print("handlers reached:", hits)
        ok = hits == ["details"]
        print("PAGE GUARD", "PASS" if ok else "FAIL")
        await b.close()

    checks = [
        (SEND_BUY_LABEL, "Send \u202a(Ctrl-Enter)\u202c", True), (SEND_BUY_LABEL, "Buy now", True), (SEND_BUY_LABEL, "Payments", False),
        (SEND_BUY_LABEL, "Sender details", False), (SEND_BUY_LABEL, "Inbox", False), (SEND_BUY_LABEL, "Proceed to checkout", True),
        (CHECKOUT_URL, "https://www.amazon.com/gp/buy/spc/handlers/display.html", True),
        (CHECKOUT_URL, "https://www.bestbuy.com/checkout/r/fast-track", True),
        (CHECKOUT_URL, "https://www.amazon.com/Apple-AirPods-Pro-2/dp/B0D1XD1ZV3", False),
        (CHECKOUT_URL, "https://mail.google.com/mail/u/0/#inbox", False),
        (BUY_INTENT, "buy me the cheapest AirPods", True), (BUY_INTENT, "order it from Amazon", True),
        (BUY_INTENT, "find which bills I need to pay this week", False), (BUY_INTENT, "compare prices of earbuds", False),
        (SEND_INTENT, "send Sarah an email saying I'm late", True), (SEND_INTENT, "read my unread emails", False),
    ]
    bad = [(p.pattern[:20], s, want) for p, s, want in checks if bool(p.search(s)) != want]
    print("PATTERNS", "PASS" if not bad else f"FAIL {bad}")


asyncio.run(main())
