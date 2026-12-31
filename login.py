import os
import time

from dotenv import load_dotenv
import perf_logger

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.desired_capabilities import DesiredCapabilities
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


def _diagnostics(sb):
    """Snapshot of what the browser is looking at, for debugging login failures."""
    try:
        d = sb.driver
        try:
            body = " ".join(d.find_element(By.TAG_NAME, "body").text.split())
        except Exception:
            body = ""
        iframes = []
        for f in d.find_elements(By.CSS_SELECTOR, "iframe"):
            try:
                iframes.append(f"{(f.get_attribute('src') or '')[:80]}|{f.get_attribute('title')}|{f.size.get('width')}x{f.size.get('height')}")
            except Exception:
                iframes.append("stale")
        errors = []
        for e in d.find_elements(By.CSS_SELECTOR, "mat-error, .error, .alert, [role='alert'], .invalid-feedback, .snack-bar-container, .mat-mdc-snack-bar-label"):
            try:
                if e.text.strip():
                    errors.append(e.text.strip()[:120])
            except Exception:
                pass
        cf = d.execute_script("return !!(document.querySelector('[name=cf-turnstile-response], .cf-turnstile, #challenge-form'))")
        return (
            f"url={d.current_url} | title={d.title!r} | iframes={iframes} | cf_widget={cf} | "
            f"username_input={len(d.find_elements(By.XPATH, '//input[@name=\'username\']'))} | "
            f"errors={errors} | body_start={body[:150]!r} | body_end={body[-250:]!r}"
        )
    except Exception as diag_error:
        return f"diagnostics unavailable ({type(diag_error).__name__}: {diag_error})"


_HOOK_JS = """
window.__msgs = [];
window.addEventListener('message', function(e) {
  try {
    var o = e.origin, d = e.data, t = (typeof d === 'string') ? d : JSON.stringify(d);
    if (o.indexOf('challenges.cloudflare.com') >= 0) {
      var m = t.match(/"event":"([^"]+)"/); window.__msgs.push('cf:' + (m ? m[1] : t.slice(0, 80)));
    } else if (t.indexOf('xhr-event') >= 0 && t.indexOf('"progress"') < 0) {
      window.__msgs.push('xhr:' + t.slice(0, 260));
    } else if (t.indexOf('ready') < 0 && t.indexOf('XD') < 0 && t.indexOf('progress') < 0 && o.indexOf('ussquash') >= 0) {
      window.__msgs.push('usq:' + t.slice(0, 200));
    }
  } catch (err) {}
});
"""


def _install_hook(sb):
    try:
        sb.driver.execute_script(_HOOK_JS)
    except Exception:
        pass


def _messages(sb):
    try:
        msgs = sb.driver.execute_script("return window.__msgs || []")
        return msgs[-15:]
    except Exception:
        return ["messages unavailable"]


def _turnstile_token_len(sb):
    """Length of the Turnstile token if present (diagnostic only; login works locally without one)."""
    try:
        return sb.driver.execute_script(
            "var i=document.querySelector('[name=cf-turnstile-response]');return i?i.value.length:-1"
        )
    except Exception:
        return -2


def login_to_clublocker(sb):
    start_time = perf_logger.log_perf_start("login_to_clublocker")
    timeout = 10
    load_dotenv()
    username = os.getenv("username")
    password = os.getenv("password")

    step = "start"
    trace = []
    try:
        # Navigate using UC mode with reconnect for stealth
        print("Navigating to clublocker.com with UC reconnect...")
        nav_start = perf_logger.log_perf_start("login:navigate_to_site")
        sb.uc_open_with_reconnect("https://clublocker.com/", reconnect_time=4)
        perf_logger.log_perf_end("login:navigate_to_site", nav_start)
        step = "wait_for_username_field"
        _install_hook(sb)
        d1 = _diagnostics(sb); trace.append(f"[after navigate] {d1}")
        print(f"[login-diag] after navigate: {d1}")

        # Find and fill login fields
        print("Finding login fields...")
        username_field = WebDriverWait(sb.driver, timeout).until(
            EC.presence_of_element_located((By.XPATH, "//input[@name='username']"))
        )
        password_field = sb.driver.find_element(By.XPATH, "//input[@name='password']")

        step = "enter_credentials"
        print("Entering credentials...")
        username_field.clear()
        username_field.send_keys(username)
        password_field.clear()
        password_field.send_keys(password)

        # Click login button
        token_len = _turnstile_token_len(sb)
        trace.append(f"[before click] turnstile_token_len={token_len} msgs={_messages(sb)}")
        step = "click_login"
        print("Clicking login button...")
        login_click_start = perf_logger.log_perf_start("login:submit_and_wait")
        current_url = sb.driver.current_url
        login_button = sb.driver.find_element(By.XPATH, "//button[@type='submit']")
        login_button.click()

        # Cloudflare challenge appears AFTER login click
        print("Checking for Cloudflare challenge after login...")
        time.sleep(3)

        step = "cloudflare_check"
        d2 = _diagnostics(sb); trace.append(f"[after login click +3s] {d2} | msgs={_messages(sb)}")
        print(f"[login-diag] after login click: {d2}")
        captcha_frames = sb.driver.find_elements(By.CSS_SELECTOR, "iframe")
        if captcha_frames:
            print(f"Cloudflare challenge detected ({len(captcha_frames)} iframes), attempting bypass...")
            try:
                sb.uc_gui_click_cf()
                time.sleep(3)
                print("Challenge bypass attempted")
                trace.append("[cf bypass] uc_gui_click_cf returned without error")
            except Exception as e:
                print(f"Challenge bypass error: {type(e).__name__}")
                trace.append(f"[cf bypass] raised {type(e).__name__}: {str(e)[:150]}")
        else:
            print("No Cloudflare challenge detected")

        # Wait for URL to change (successful login redirects away from login page)
        step = "wait_for_redirect"
        d3 = _diagnostics(sb); trace.append(f"[after cf handling] {d3}")
        print(f"[login-diag] after cloudflare handling: {d3}")
        print("Waiting for redirect...")
        WebDriverWait(sb.driver, 20).until(EC.url_changes(current_url))
        perf_logger.log_perf_end("login:submit_and_wait", login_click_start)

        print(f"Login successful. Current URL: {sb.driver.current_url}")
        perf_logger.log_perf_end("login_to_clublocker", start_time)

    except Exception as e:
        diag = _diagnostics(sb) + f" | msgs={_messages(sb)}"
        print(f"Login failed at step '{step}': {type(e).__name__}: {str(e)}")
        print(f"[login-diag] at failure: {diag}")
        perf_logger.log_perf_end("login_to_clublocker", start_time)
        # Selenium timeouts have an empty message; surface the step and page state instead.
        raise RuntimeError(
            f"Login failed at step '{step}' ({type(e).__name__}): {str(e).strip() or 'no message'} || "
            f"at failure: {diag} || trace: {' >> '.join(trace)}"
        ) from e
