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
            body = d.find_element(By.TAG_NAME, "body").text
        except Exception:
            body = ""
        body = " ".join(body.split())[:300]
        return (
            f"url={d.current_url} | title={d.title!r} | "
            f"iframes={len(d.find_elements(By.CSS_SELECTOR, 'iframe'))} | "
            f"username_input={len(d.find_elements(By.XPATH, '//input[@name=\'username\']'))} | "
            f"body={body!r}"
        )
    except Exception as diag_error:
        return f"diagnostics unavailable ({type(diag_error).__name__}: {diag_error})"


def login_to_clublocker(sb):
    start_time = perf_logger.log_perf_start("login_to_clublocker")
    timeout = 10
    load_dotenv()
    username = os.getenv("username")
    password = os.getenv("password")

    step = "start"
    try:
        # Navigate using UC mode with reconnect for stealth
        print("Navigating to clublocker.com with UC reconnect...")
        nav_start = perf_logger.log_perf_start("login:navigate_to_site")
        sb.uc_open_with_reconnect("https://clublocker.com/", reconnect_time=4)
        perf_logger.log_perf_end("login:navigate_to_site", nav_start)
        step = "wait_for_username_field"
        print(f"[login-diag] after navigate: {_diagnostics(sb)}")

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
        print(f"[login-diag] after login click: {_diagnostics(sb)}")
        captcha_frames = sb.driver.find_elements(By.CSS_SELECTOR, "iframe")
        if captcha_frames:
            print(f"Cloudflare challenge detected ({len(captcha_frames)} iframes), attempting bypass...")
            try:
                sb.uc_gui_click_cf()
                time.sleep(3)
                print("Challenge bypass attempted")
            except Exception as e:
                print(f"Challenge bypass error: {type(e).__name__}")
        else:
            print("No Cloudflare challenge detected")

        # Wait for URL to change (successful login redirects away from login page)
        step = "wait_for_redirect"
        print(f"[login-diag] after cloudflare handling: {_diagnostics(sb)}")
        print("Waiting for redirect...")
        WebDriverWait(sb.driver, 20).until(EC.url_changes(current_url))
        perf_logger.log_perf_end("login:submit_and_wait", login_click_start)

        print(f"Login successful. Current URL: {sb.driver.current_url}")
        perf_logger.log_perf_end("login_to_clublocker", start_time)

    except Exception as e:
        diag = _diagnostics(sb)
        print(f"Login failed at step '{step}': {type(e).__name__}: {str(e)}")
        print(f"[login-diag] at failure: {diag}")
        perf_logger.log_perf_end("login_to_clublocker", start_time)
        # Selenium timeouts have an empty message; surface the step and page state instead.
        raise RuntimeError(
            f"Login failed at step '{step}' ({type(e).__name__}): {str(e).strip() or 'no message'} || {diag}"
        ) from e
