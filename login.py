import json
import os
import re
import time
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv
import perf_logger

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.desired_capabilities import DesiredCapabilities
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


# ---------------------------------------------------------------------------
# Login diagnostics
#
# The /reservations and /chat endpoints are unauthenticated, so everything below is
# REDACTED: no usernames, emails, passwords, tokens or account names are ever emitted.
# Only shapes (lengths, counts, statuses, hosts/paths) are reported.
#
# How the club site logs in (observed): typing in the username box fires a
# users_for_email/<typed-so-far> lookup per keystroke through a cross-origin proxy iframe
# (api.ussquash.com/static/proxy.html); the page then logs in and stores a
# `token_usq-clublocker` entry in localStorage ~3s after the click, followed by a redirect.
# So "token set?" is the decisive success signal, and the lookup responses tell us whether
# the site resolved our username.
# ---------------------------------------------------------------------------
_HOOK_JS = r"""
window.__rs = []; window.__cf = [];
window.addEventListener('message', function(e) {
  try {
    var o = e.origin, d = e.data, t = (typeof d === 'string') ? d : JSON.stringify(d);
    if (o.indexOf('challenges.cloudflare.com') >= 0) {
      var m = t.match(/"event":"([^"]+)"/);
      if (m && m[1] !== 'food' && window.__cf.length < 12) window.__cf.push(m[1]);
    } else if (t.indexOf('["response"') === 0 && window.__rs.length < 300) {
      var st = t.match(/"status":(\d+)/), da = t.match(/"data":"((?:[^"\\]|\\.)*)"/);
      var data = da ? da[1] : '';
      window.__rs.push([st ? parseInt(st[1], 10) : -1, (data === '[]' || data === '') ? 0 : data.length]);
    }
  } catch (err) {}
});
"""

_MAIN_REQUESTS_JS = r"""
return performance.getEntriesByType('resource')
  .filter(function(e) { return !/\.(js|css|png|svg|woff2?|jpe?g|gif|ico)(\?|$)/.test(e.name)
    && !/analytics|googletag|intercom|posthog|facebook|doubleclick|stripe/.test(e.name); })
  .map(function(e) { return [e.initiatorType, e.name.split('?')[0].replace(/^https?:\/\//, '').slice(0, 70), e.responseStatus]; })
  .slice(0, 14);
"""

_PROXY_REQUESTS_JS = r"""
return performance.getEntriesByType('resource').map(function(e) {
  return [e.name.indexOf('users_for_email') >= 0 ? 'lookup' : e.name.split('?')[0].replace(/^https?:\/\//, '').slice(0, 70), e.responseStatus];
});
"""


def _login_state(driver):
    """Decide the login outcome from the page, not from "the URL changed".

    Returns ("ok", url) once the site stored its token or left /login, ("rejected", message)
    when the site bounced back to /login?data={"error":[...]} (e.g. unknown user / bad password),
    or None while still waiting. A bare URL change is NOT success: a rejected login also changes it.
    """
    try:
        token = driver.execute_script("return !!localStorage.getItem('token_usq-clublocker')")
    except Exception:
        token = False
    url = driver.current_url
    parsed = urlparse(url)
    if token or not parsed.path.startswith("/login"):
        return ("ok", url)
    payload = parse_qs(parsed.query).get("data")
    if payload:
        try:
            errors = json.loads(payload[0]).get("error") or [payload[0][:120]]
        except Exception:
            errors = [payload[0][:120]]
        return ("rejected", _redact("; ".join(str(e) for e in errors))[:200])
    return None


_FINGERPRINT_JS = r"""
var gl = null, renderer = '?';
try {
  var c = document.createElement('canvas'); gl = c.getContext('webgl') || c.getContext('experimental-webgl');
  var ext = gl && gl.getExtension('WEBGL_debug_renderer_info');
  renderer = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : (gl ? 'no-debug-ext' : 'no-webgl');
} catch (e) { renderer = 'err'; }
return {
  ua: navigator.userAgent, webdriver: navigator.webdriver, platform: navigator.platform,
  languages: navigator.languages, cores: navigator.hardwareConcurrency, memory: navigator.deviceMemory,
  plugins: navigator.plugins.length, has_chrome_obj: !!window.chrome,
  tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
  inner: [innerWidth, innerHeight], screen: [screen.width, screen.height], dpr: devicePixelRatio,
  webgl: renderer
};
"""


def _versions(sb):
    """Library/browser versions actually running (the Docker pip layer can be stale)."""
    try:
        import seleniumbase
        sbv = seleniumbase.__version__
    except Exception:
        sbv = "?"
    chrome = _safe(lambda: sb.driver.capabilities.get("browserVersion", "?"), "chrome?")
    return (f"seleniumbase={sbv} chrome={chrome} force_headless={os.getenv('FORCE_HEADLESS')!r} proxy={'SET' if os.getenv('PROXY_URL') else 'none'} {os.getenv('PROXY_RELAY_STATUS', '')} "
            f"display={os.getenv('DISPLAY')!r}")


def _install_hook(sb):
    try:
        sb.driver.execute_script(_HOOK_JS)
    except Exception:
        pass


def _redact(text):
    """Strip ids and emails: error bodies of unauthenticated endpoints are public."""
    text = re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "<email>", str(text))
    return re.sub(r"\d{3,}", "#", text)


def _safe(fn, default):
    try:
        return fn()
    except Exception as err:
        return f"{default}({type(err).__name__})"


def _proxy_requests(d):
    """Requests made by the cross-origin proxy iframe, read via its own Resource Timing."""
    from collections import Counter
    out = {"frames": 0, "lookups": {}, "other": []}
    try:
        frames = [f for f in d.find_elements(By.CSS_SELECTOR, "iframe") if "ussquash" in (f.get_attribute("src") or "")]
        out["frames"] = len(frames)
        if frames:
            try:
                d.switch_to.frame(frames[0])
                entries = d.execute_script(_PROXY_REQUESTS_JS)
            finally:
                d.switch_to.default_content()
            out["lookups"] = dict(Counter(st for name, st in entries if name == "lookup"))
            out["other"] = [[_redact(e[0]), e[1]] for e in entries if e[0] != "lookup"][:8]
    except Exception as err:
        out["error"] = type(err).__name__
    return out


def _login_report(sb, label, env_shape="", page=False):
    """One compact, redacted snapshot of everything that can explain a login failure."""
    from collections import Counter
    d = sb.driver
    r = {"at": label}
    r["url"] = _redact(_safe(lambda: d.current_url, "url?"))
    r["token"] = _safe(lambda: d.execute_script("return localStorage.getItem('token_usq-clublocker') ? 'SET' : 'none'"), "token?")
    r["ready"] = _safe(lambda: d.execute_script("return document.readyState"), "ready?")
    r["turnstile_len"] = _safe(lambda: d.execute_script(
        "var i=document.querySelector('[name=cf-turnstile-response]');return i?i.value.length:-1"), "ts?")
    r["cf_events"] = _safe(lambda: d.execute_script("return window.__cf || []"), "cf?")
    rs = _safe(lambda: d.execute_script("return window.__rs || []"), "rs?")
    if isinstance(rs, list):
        r["proxy_responses"] = dict(Counter(f"{st}:{'empty' if n == 0 else 'nonempty'}" for st, n in rs))
    else:
        r["proxy_responses"] = rs
    r["proxy_iframe"] = _proxy_requests(d)
    mr = _safe(lambda: d.execute_script(_MAIN_REQUESTS_JS), "main?")
    r["main_requests"] = [[a, _redact(b), c] for a, b, c in mr] if isinstance(mr, list) else mr
    r["form"] = _safe(lambda: d.execute_script(
        "var u=document.querySelector('input[name=username]'),p=document.querySelector('input[name=password]'),"
        "b=document.querySelector('button[type=submit]');"
        "return {typed_user_len:u?u.value.length:-1,typed_pw_len:p?p.value.length:-1,"
        "typed_user_has_at:u?u.value.indexOf('@')>=0:null,btn_disabled:b?b.disabled:null,"
        "form_invalid:!!document.querySelector('form.ng-invalid, .ng-invalid.ng-touched')}"), "form?")
    r["form_errors"] = _safe(lambda: [_redact(e.text.strip()[:100]) for e in d.find_elements(
        By.CSS_SELECTOR, "mat-error, .error, .alert, [role='alert'], .invalid-feedback, .mat-mdc-snack-bar-label")
        if e.text.strip()][:5], "errs?")
    r["env"] = env_shape
    if page:
        r["fingerprint"] = _safe(lambda: d.execute_script(_FINGERPRINT_JS), "fp?")
        # Title/body of a logged-in page contain the user's name, phone and stats: only capture
        # them while we are on the public /login page.
        on_login = urlparse(d.current_url).path.startswith("/login") if r["url"] != "url?" else False
        if on_login:
            body = _safe(lambda: " ".join(d.find_element(By.TAG_NAME, "body").text.split()), "body?")
            r["title"] = _safe(lambda: d.title, "title?")
            r["page_tail"] = _redact(body[-260:]) if isinstance(body, str) else body
        else:
            r["page_text"] = "omitted (not on /login)"
    return r


def _fmt(report):
    import json
    return json.dumps(report, default=str, separators=(",", ":"))


_WEBRTC_JS = """const done = arguments[arguments.length-1];
const pc = new RTCPeerConnection({iceServers:[{urls:'stun:stun.cloudflare.com:3478'}]});
let n = 0; pc.onicecandidate = e => { if (e.candidate) n++; else done(n); };
pc.createDataChannel('x'); pc.createOffer().then(o => pc.setLocalDescription(o)); setTimeout(() => done(n), 8000);"""


def _egress_check(sb):
    """With PROXY_URL set, ask from inside Chrome which IP Cloudflare sees.

    Runs after the login attempt so it cannot influence it. Reports PROXY/OTHER and a country
    code, never an address (failure reports are public).
    """
    raw = os.getenv("PROXY_URL")
    if not raw:
        return "egress=PROXY_URL_not_set"
    try:
        d = sb.driver
        d.get("https://challenges.cloudflare.com/cdn-cgi/trace")
        trace = dict(l.split("=", 1) for l in d.find_element(By.TAG_NAME, "body").text.splitlines() if "=" in l)
        exit_ = "PROXY" if trace.get("ip") == urlparse(raw if "//" in raw else "//" + raw).hostname else "OTHER"
        d.set_script_timeout(15)
        result = f"egress={exit_} loc={trace.get('loc')} webrtc_candidates={d.execute_async_script(_WEBRTC_JS)}"
    except Exception as e:
        result = f"egress=check_failed:{type(e).__name__}"
    os.environ["EGRESS_CHECK"] = result
    return result


def login_to_clublocker(sb):
    start_time = perf_logger.log_perf_start("login_to_clublocker")
    timeout = 10
    load_dotenv()
    username = os.getenv("username")
    password = os.getenv("password")
    # Shapes only, never values (see redaction note above).
    env_shape = (f"username_set={bool(username)} username_len={len(username or '')} "
                 f"username_has_at={'@' in (username or '')} password_set={bool(password)} password_len={len(password or '')}")

    env_shape += " " + _versions(sb)

    step = "start"
    reports = []
    try:
        if not username or not password:
            raise RuntimeError(f"missing credentials in environment ({env_shape})")

        # Navigate using UC mode with reconnect for stealth
        print("Navigating to clublocker.com with UC reconnect...")
        nav_start = perf_logger.log_perf_start("login:navigate_to_site")
        step = "navigate"
        sb.uc_open_with_reconnect("https://clublocker.com/", reconnect_time=4)
        perf_logger.log_perf_end("login:navigate_to_site", nav_start)
        _install_hook(sb)

        # Find and fill login fields
        step = "wait_for_username_field"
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
        login_button = sb.driver.find_element(By.XPATH, "//button[@type='submit']")
        login_button.click()

        # Cloudflare challenge appears AFTER login click
        print("Checking for Cloudflare challenge after login...")
        # 25s: on a slower path the widget is not clickable yet at 3s.
        time.sleep(25)

        step = "cloudflare_check"
        reports.append(_login_report(sb, "25s_after_click", env_shape))
        print(f"[login-diag] {_fmt(reports[-1])}")
        captcha_frames = sb.driver.find_elements(By.CSS_SELECTOR, "iframe")
        if captcha_frames:
            print(f"Cloudflare challenge detected ({len(captcha_frames)} iframes), attempting bypass...")
            try:
                # Keyboard-driven (Tab to the checkbox, then Space) instead of mouse-coordinate clicks,
                # which miss under Xvfb. No-op when no Turnstile page is detected.
                sb.uc_gui_handle_captcha()
                time.sleep(3)
                print("Challenge bypass attempted")
            except Exception as e:
                print(f"Challenge bypass error: {type(e).__name__}")
        else:
            print("No Cloudflare challenge detected")

        # Wait for URL to change (successful login redirects away from login page)
        step = "wait_for_redirect"
        print("Waiting for redirect...")
        state, detail = WebDriverWait(sb.driver, 20).until(lambda d: _login_state(d))
        if state == "rejected":
            raise RuntimeError(f"site rejected the login: {detail}")
        perf_logger.log_perf_end("login:submit_and_wait", login_click_start)

        print(f"Login successful. Current URL: {sb.driver.current_url}")
        if os.getenv("PROXY_URL"):
            print(f"[login-diag] {_egress_check(sb)}")
        perf_logger.log_perf_end("login_to_clublocker", start_time)

    except Exception as e:
        failure = _login_report(sb, "failure", env_shape, page=True)
        print(f"Login failed at step '{step}': {type(e).__name__}: {str(e)}")
        print(f"[login-diag] {_fmt(failure)}")
        egress = _egress_check(sb)
        print(f"[login-diag] {egress}")
        perf_logger.log_perf_end("login_to_clublocker", start_time)
        # Selenium timeouts have an empty message; surface the step and redacted page state instead.
        raise RuntimeError(
            f"Login failed at step '{step}' ({type(e).__name__}): {str(e).strip() or 'no message'} "
            f"|| {egress} || REPORT {_fmt([*reports, failure])}"
        ) from e
