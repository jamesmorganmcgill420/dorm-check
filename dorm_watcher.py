"""
VMU dormitory vacancy watcher (GitHub Actions version).
Checks Dormitory No. 2 (Vytauto pr. 71, Kaunas) every ~10 minutes and sends a loud phone alert (via ntfy.sh) when a room appears.
"""
import datetime
import os
import random
import re
import sys
import time
import traceback

import requests
from playwright.sync_api import sync_playwright

# ===================== EDIT THESE =====================
# Read from GitHub Secrets (set in the repo settings), never written in the code.
USERNAME = os.environ["VMU_USERNAME"]
PASSWORD = os.environ["VMU_PASSWORD"]
NTFY_TOPIC = os.environ["NTFY_TOPIC"]
# ======================================================

LOGIN_URL = "https://studentas.vdu.lt/dormitory/login"
STUDENT_SEARCH_URL = "https://studentas.vdu.lt/dormitory/student/search"
NO_VACANCY_TEXT = "No vacancies were found"

# Only regions whose name contains one of these words are checked ("Kaunas" matches only Kaunas, not Kauno raj.).
WANTED_REGIONS = ["Kaunas"]

# Only the dormitory whose name matches this is checked: "No. 2" (not No. 20 etc.) or "Vytauto".
WANTED_DORM = re.compile(r"\bNo\.?\s*2\b|Vytauto", re.I)

# Each scheduled run does one check. When the site doesn't answer at all, retrying from the same
# server doesn't help, so a run fails fast (about a minute) and the next run (new server) tries again.
CHECKS_PER_RUN = 1
GAP_SECONDS = 0
CHECK_ATTEMPTS = 2
RETRY_WAIT = 3
RUN_BUDGET_SECONDS = 240
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def diagnose():
    """After a timeout, test each connection stage separately and print where it stops."""
    import socket
    import ssl
    host = "studentas.vdu.lt"
    print("  --- connection diagnosis ---")
    t = time.time()
    try:
        ip = socket.gethostbyname(host)
        print(f"  DNS ok ({ip}) in {time.time() - t:.1f}s")
    except Exception as e:
        print(f"  DNS FAILED after {time.time() - t:.1f}s: {e}")
        return
    t = time.time()
    try:
        sock = socket.create_connection((ip, 443), timeout=10)
        print(f"  TCP connect ok in {time.time() - t:.1f}s")
    except Exception as e:
        print(f"  TCP connect FAILED after {time.time() - t:.1f}s: {e}")
        return
    t = time.time()
    try:
        sock.settimeout(10)
        tls = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        print(f"  TLS handshake ok in {time.time() - t:.1f}s")
    except Exception as e:
        print(f"  TLS handshake FAILED after {time.time() - t:.1f}s: {e}")
        sock.close()
        return
    t = time.time()
    try:
        tls.sendall(f"GET /dormitory/login HTTP/1.1\r\nHost: {host}\r\nUser-Agent: {USER_AGENT}\r\nConnection: close\r\n\r\n".encode())
        first = tls.recv(200).decode("latin-1").split("\r\n")[0]
        print(f"  HTTP reply in {time.time() - t:.1f}s: {first or '(empty reply)'}")
    except Exception as e:
        print(f"  HTTP reply FAILED after {time.time() - t:.1f}s: {e}")
    finally:
        tls.close()
    print("  --- end diagnosis ---")


def notify(message, urgent=False):
    # urgent=True sends at ntfy's highest priority (loud, long vibration, can bypass Do Not Disturb)
    headers = {"Priority": "urgent", "Tags": "rotating_light"} if urgent else {}
    try:
        requests.post(f"https://ntfy.sh/{NTFY_TOPIC}", data=message.encode("utf-8"),
                      headers=headers, timeout=15)
    except Exception as e:
        print("Could not send notification:", e)


def settle(page):
    """Wait for the page to calm down, but never fail just because it keeps loading."""
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(1000)


def real_options(select):
    opts = select.locator("option").evaluate_all(
        "els => els.map(e => ({v: e.value, t: e.textContent.trim()}))"
    )
    return [o for o in opts if o["v"].strip() != ""]


def switch_to_english(page):
    for sel in ["a[href*='lang=en']", "a[href*='/en']", "img[src*='gb']",
                "img[src*='en.']", "img[alt*='ngl' i]", "img[alt='EN']"]:
        el = page.locator(sel)
        if el.count():
            el.first.click()
            settle(page)
            print("  switched to English")
            return
    print("  WARNING: could not find the English flag")


def login(page):
    # The site sometimes rejects correct credentials; reloading the page and trying again fixes it.
    for attempt in range(1, 4):
        # "commit" = proceed as soon as the server starts answering, instead of waiting for the whole page.
        page.goto(LOGIN_URL, wait_until="commit", timeout=20000)
        page.locator("input[type=password]").first.wait_for(state="visible", timeout=30000)
        page.wait_for_timeout(2000)
        switch_to_english(page)
        page.locator("input[type=password]").first.wait_for(state="visible")
        page.wait_for_timeout(2000)
        page.locator("input[type=password]").first.fill(PASSWORD)
        page.locator("input[type=text], input[type=email], input:not([type])").first.fill(USERNAME)
        page.locator("input[type=password]").first.press("Enter")
        settle(page)
        if page.locator("input[type=password]").count() == 0:
            break  # password box is gone, so we are logged in
        print(f"  login rejected (try {attempt} of 3), reloading and trying again")
        page.wait_for_timeout(3000)
    else:
        raise RuntimeError("login was rejected 3 times in a row")
    print("  after login, page is:", page.url)

    if page.locator("select").count() < 3:
        # Open the student-room search page: click the link on the menu page (matched by its address,
        # not by its text). If that link isn't found, open the address directly as a fallback.
        link = page.locator("a[href*='/dormitory/student']")
        if link.count():
            print("  clicking:", link.first.get_attribute("href"))
            link.first.click()
        else:
            hrefs = [a.get_attribute("href") for a in page.locator("a").all()]
            print("  student link not found. Links on the menu page:", hrefs)
            print("  opening the address directly instead")
            page.goto(STUDENT_SEARCH_URL, wait_until="commit", timeout=45000, referer=page.url)
        page.locator("select").first.wait_for(state="visible", timeout=45000)
        settle(page)
        page.wait_for_timeout(1500)
        print("  opened student rooms:", page.url)
    print("  dropdowns found:", page.locator("select").count())


def search_and_wait(page):
    """Presses Search, then waits up to 25 s for the "No vacancies" message.
    Returns True if the message appeared."""
    page.get_by_role("button", name=re.compile(r"Search|Ieškoti", re.I)).click()
    settle(page)
    try:
        page.get_by_text(NO_VACANCY_TEXT).first.wait_for(state="visible", timeout=25000)
        return True
    except Exception:
        return False


def check_all_regions(page):
    found = []
    regions = real_options(page.locator("select").nth(0))
    print("  regions on site:", [r["t"] for r in regions])
    regions = [r for r in regions if any(w.lower() in r["t"].lower() for w in WANTED_REGIONS)]
    print("  regions checked:", [r["t"] for r in regions])
    if not regions:
        raise RuntimeError("no matching regions found on the page")

    for region in regions:
        page.locator("select").nth(0).select_option(value=region["v"])
        page.wait_for_timeout(1500)

        # Dormitory dropdown: pick Dormitory No. 2 specifically.
        sel = page.locator("select").nth(1)
        dorms = real_options(sel)
        print("  dormitories listed:", [d["t"] for d in dorms])
        match = [d for d in dorms if WANTED_DORM.search(d["t"])]
        if not match:
            raise RuntimeError("Dormitory No. 2 not found in the dormitory dropdown")
        sel.select_option(value=match[0]["v"])
        print("  dormitory selected:", match[0]["t"])
        page.wait_for_timeout(1500)

        # Accomodation dropdown: first real option (Place (bed)).
        sel = page.locator("select").nth(2)
        opts = real_options(sel)
        print("  accommodation options:", [o["t"] for o in opts])
        if opts:
            sel.select_option(value=opts[0]["v"])
            page.wait_for_timeout(800)

        no_vacancies = search_and_wait(page)
        if not no_vacancies:
            # Message not seen: search once more before believing it (avoids false alarms).
            print(f"  {region['t']}: message not seen, searching again to confirm...")
            page.wait_for_timeout(3000)
            no_vacancies = search_and_wait(page)

        text = page.inner_text("body")
        if no_vacancies:
            print(f"  {region['t']}: no vacancies")
        else:
            print(f"  {region['t']}: CHANGED!")
            found.append(f"{region['t']} / {match[0]['t']}")
    return found


def run_session(num_checks):
    """Logs in, then checks several times, a few minutes apart.
    Returns (regions_found, successful_checks, last_error)."""
    notified = set()
    successes, last_error = 0, None
    started = time.time()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = page = None
        try:
            for i in range(num_checks):
                if i > 0:
                    time.sleep(GAP_SECONDS)
                for attempt in range(1, CHECK_ATTEMPTS + 1):
                    if time.time() - started > RUN_BUDGET_SECONDS:
                        print("  time budget used up, giving up on this run")
                        break
                    try:
                        if context is None:  # (re)login when needed
                            context = browser.new_context(locale="en-US", user_agent=USER_AGENT)
                            page = context.new_page()
                            page.set_default_timeout(45000)
                            login(page)
                        found = check_all_regions(page)
                        successes += 1
                        for region in found:
                            if region not in notified:  # one alert per region per run
                                notified.add(region)
                                notify(f"ROOM POSSIBLY AVAILABLE in Dormitory No. 2 ({region})! Go check studentas.vdu.lt/dormitory now!", urgent=True)
                        break
                    except Exception as e:
                        traceback.print_exc()
                        last_error = e
                        print(f"Attempt {attempt} of {CHECK_ATTEMPTS} failed: {e}")
                        if attempt == 1 and "Timeout" in str(e):
                            diagnose()
                        try:
                            context.close()
                        except Exception:
                            pass
                        context = page = None  # login again on the next attempt
                        if attempt < CHECK_ATTEMPTS:
                            time.sleep(RETRY_WAIT)
        finally:
            browser.close()
    return notified, successes, last_error


def main():
    """GitHub Actions runs this once every ~10 minutes, so one check per run."""
    if os.environ.get("TEST_NOTIFY") == "1":
        notify("Dorm watcher test: notifications work.")
    print(time.strftime("%H:%M:%S"), "checking...")
    notified, successes, error = run_session(CHECKS_PER_RUN)
    if successes == 0:
        print(f"  This check failed: {error}")
        sys.exit(1)  # marks the run red so GitHub emails you
    print("  check OK")


if __name__ == "__main__":
    main()
