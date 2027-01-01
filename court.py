import json
import os
import time
from datetime import datetime
import traceback

import parsedatetime

import squash
from dateutil import parser
from dotenv import load_dotenv
import re
import login
import perf_logger
from session_manager import SessionManager

from flask import Flask, jsonify, request
from selenium import webdriver
from selenium.common.exceptions import NoSuchElementException, StaleElementReferenceException, TimeoutException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.desired_capabilities import DesiredCapabilities
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


class Booking:
    def __init__(self, date, time, status=None, court=None, success=None):
        self.date = parser.parse(date).strftime("%Y-%m-%d")
        self.time = parser.parse(time).strftime("%-I:%M %p").lower()
        self.status = status
        self.court = self.extract_number(court)
        self.success = success

    def to_dict(self):
        return {
            "date": self.date,
            "time": self.time,
            "status": self.status,
            "court": self.court,
            "success": self.success
        }
    
    def extract_number(self, text):
        if text:
            match = re.search(r'-?\d+\.?\d*', text)
            if match:
                num_str = match.group()
                return int(num_str)
        return None




class ToastError(Exception):
    """Custom exception for toast-related errors"""

    def __init__(self, message, toast_text=None):
        super().__init__(message)
        self.toast_text = toast_text


TOAST_SELECTOR = ".mat-mdc-snack-bar-label"
UNCONFIRMED = "Booking unconfirmed: check your reservations before retrying."


class BookingListener:
    def __init__(self, driver):
        self.driver = driver
        self.toast_history = []

    def confirm(self, timeout=2):
        """Wait for toast containing specific text"""
        selector = TOAST_SELECTOR
        expected_options = [
            "There are empty spots",
            "maximum",
            "too far ahead",
            "back-to-back",
            "does not allow",
            "cannot enter a score",
            "4 hours before it is scheduled"
        ]

        try:
            toast = WebDriverWait(self.driver, timeout).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, selector))
            )
            for expected_text in expected_options:
                if expected_text.lower() in toast.text.lower():
                    # Raise custom error when toast is found
                    raise ToastError(
                        f"Booking failed: {toast.text}", toast_text=toast.text
                    )
            # If we get here, toast was found but didn't match expected error text
            print(f"Warning! new toast found: {toast.text}")
            return None
        except TimeoutException:
            # No toast found within timeout - this is good (no error)
            return None


    def wait_for_outcome(self, modal, timeout=15):
        """Watch what the site does after the booking button is clicked.

        Observed behaviour: on success the request returns 200, the dialog closes and NO toast is
        shown. On a rejected booking the request returns an error, the dialog STAYS open and an
        error toast appears shortly after the response. So: any toast means failure (raises
        ToastError); a closed dialog means the request was accepted (returns True); nothing either
        way within `timeout` returns False (unknown outcome).
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            text = self.driver.execute_script(
                "return Array.from(document.querySelectorAll(arguments[0])).map(e => e.innerText).join(' ')",
                TOAST_SELECTOR,
            ).replace("Dismiss", "").strip()
            if text:
                raise ToastError(f"Booking failed: {text}", toast_text=text)
            try:
                if not modal.is_displayed():
                    return True
            except Exception:  # element detached from the page: the dialog is gone
                return True
            time.sleep(0.1)
        return False


def booking_on_grid(driver, start_text, timeout=10):
    """True if the day's grid shows a slot starting at `start_text` that carries our name.

    The grid updates by itself about a second after a successful booking; if it has not, reload once
    so the answer comes from the site's own state rather than from a stale page.
    """
    load_dotenv()
    name = os.getenv("full_name")

    def found(d):
        for slot in d.find_elements(By.CSS_SELECTOR, ".slot.match"):
            title = slot.get_attribute("title") or ""
            if name in title and title.lstrip().startswith(start_text):
                return True
        return False

    for attempt in range(2):
        try:
            WebDriverWait(driver, timeout, ignored_exceptions=(StaleElementReferenceException,)).until(found)
            return True
        except TimeoutException:
            if attempt == 0:
                driver.get(driver.current_url)
    return False


def parse_time(text):
    try:
        start_time = datetime.strptime(text, "%I:%M %p").time()
        return start_time
    except:
        return None


def parse_slot_time(separator, text):
    if separator in text.lower():
        parts = text.lower().split(separator, 1)
        if len(parts) == 2:
            return parse_time(parts[0])


def find_slots(booking, driver):
    start_time = perf_logger.log_perf_start("find_slots")
    booking_time = parser.parse(booking.time)

    print(f'Booking time: {booking_time.strftime("%-I:%M %p")} on {booking.date}')
    try:
        columns = WebDriverWait(driver, 20).until(
            EC.presence_of_all_elements_located((By.CSS_SELECTOR, ".column.slots"))
        )
        print(f"column length: {len(columns)}")
        columns.pop()
        elements = []
        for column in columns:
            try:
                slots = column.find_elements(By.CSS_SELECTOR, ".slot.open:not(.past)")
                for slot in slots:
                    elements.append(slot)
            except Exception as e:
                print(f"An error occurred: {str(e.message)}")
                return None
        for element in elements:
            slot_time = parse_slot_time(" - ", element.get_attribute("title"))
            if slot_time.strftime("%-I:%M %p") == booking_time.strftime("%-I:%M %p"):
                perf_logger.log_perf_end("find_slots", start_time)
                return element
        perf_logger.log_perf_end("find_slots", start_time)
        return None
    except Exception as e:
        print(f"An error occurred: {str(e)}")
        perf_logger.log_perf_end("find_slots", start_time)
        return None


def reserve_slot(driver, element):
    start_time = perf_logger.log_perf_start("reserve_slot")
    wait = WebDriverWait(driver, 10)
    slot_start = (element.get_attribute("title") or "").split(" - ")[0].strip()
    clicked = False  # once the booking button is clicked, the outcome is "unknown", not "failed", on any error
    try:
        driver.execute_script("arguments[0].click();", element)
        modal = WebDriverWait(driver, 10).until(
            EC.visibility_of_element_located(
                (By.CSS_SELECTOR, "[role='dialog'], .mat-dialog-container")
            )
        )
        book_prime_time(modal, driver)

        booking_listener = BookingListener(driver)
        button = wait.until(
            lambda driver: modal.find_element(
                By.CSS_SELECTOR, "button.mat-mdc-raised-button"
            )
        )
        driver.execute_script("arguments[0].click();", button)
        clicked = True

        # 1. An error toast means the booking failed.
        try:
            dialog_closed = booking_listener.wait_for_outcome(modal)
        except ToastError as e:
            return False, e.toast_text
        if not dialog_closed:
            return False, UNCONFIRMED + " The booking dialog stayed open with no error shown."
        # 2. No toast and the dialog closed: confirm in the UI that the slot is now ours.
        if booking_on_grid(driver, slot_start):
            return True, "Booking Confirmed"
        return False, UNCONFIRMED + " The slot does not show as yours on the calendar."
    except Exception as e:
        print(f"Rats! Unexpected error: {e}")
        return False, (UNCONFIRMED + f" {e}") if clicked else str(e)
    finally:
        perf_logger.log_perf_end("reserve_slot", start_time)


def check_prime_time(surface, driver):
    wait = WebDriverWait(driver, 3)
    try:
        prime_time = wait.until(
            lambda driver: surface.find_element(By.CSS_SELECTOR, ".usq-prime-time")
        )
        return prime_time
    except:
        return False


def book_prime_time(modal, driver):
    load_dotenv()
    partner_name = os.getenv("partner_name")
    wait = WebDriverWait(driver, 10)
    if check_prime_time(modal, driver):
        try:
            player_input = wait.until(
                lambda driver: modal.find_element(
                    By.CSS_SELECTOR, 'input.mat-mdc-input-element:not([readonly="true"])'
                )
            )
            player_input.clear()
            player_input.send_keys(partner_name)
            x_path = f'//span[contains(text(), "{partner_name}")]'
            dropdown = wait.until(
                lambda driver: player_input.find_element(By.XPATH, x_path)
            )
            if dropdown:
                # dropdown.click()
                driver.execute_script("arguments[0].click();", dropdown)
            return True
        except Exception as error:
            print(f"Error type: {type(error).__name__}")
            return False
    else:
        return True


def request_to_bookings(booking_json):
    booking_request = booking_json["bookings"]
    print(f"the booking request{booking_request}")
    bookings = []
    for request in booking_request:
        booking = Booking(request.get("date"), request.get("time"), request.get("status"))
        bookings.append(booking)
        print(request)
        print(booking.status)
    return bookings


def book_slots(bookings, driver):
    print("booking slots")
    for booking in bookings:
        squash.navigate_to_calendar(booking.date, driver)
        slot = find_slots(booking, driver)
        booking_status = ()
        if slot:
            booking_status = reserve_slot(driver, slot)
        else:
            booking_status = (False, "No slots found")
        print(booking_status[1])
        booking.success = booking_status[0]  # Store success boolean
        booking.status = booking_status[1]   # Store status message

    ##summarize booking
    for booking in bookings:
        print(f"Booking on {booking.date} at {booking.time}: {booking.status}")
    return bookings

def book_courts(data):
    start_time = perf_logger.log_perf_start("book_courts")
    session_mgr = SessionManager.get_instance()
    sb = session_mgr.get_driver()  # Returns SB instance
    driver = sb.driver  # Get underlying selenium driver
    print(f"booking{data}")
    bookings = request_to_bookings(data)
    print(f"the data {bookings}")
    try:
        session_mgr.ensure_logged_in()
        confirmations = book_slots(bookings, driver)
        confirmations_dict = [confirmation.to_dict() for confirmation in confirmations]
        response = json.dumps(confirmations_dict)
        print(response)
        perf_logger.log_perf_end("book_courts", start_time)

        # Determine HTTP status code based on results
        # If all succeeded, return 200
        # If any failed due to no slots, return 404
        # If any failed due to business rules (toast errors), return 409
        all_success = all(c.success for c in confirmations)
        has_no_slots = any(c.status == "No slots found" for c in confirmations)
        has_toast_errors = any(not c.success and c.status != "No slots found" for c in confirmations)

        if all_success:
            return response, 200
        elif has_no_slots and not has_toast_errors:
            return response, 404
        elif has_toast_errors:
            return response, 409
        else:
            # Mixed failures, use 409 for conflicts
            return response, 409

    except Exception as e:
        perf_logger.log_perf_end("book_courts", start_time)
        return ({"status": "error", "message": str(e)}), 500

def my_reservations():
    start_time = perf_logger.log_perf_start("my_reservations")
    session_mgr = SessionManager.get_instance()
    sb = session_mgr.get_driver()  # Returns SB instance
    driver = sb.driver  # Get underlying selenium driver
    try:
        load_dotenv()
        full_name=os.getenv('full_name')
        days = squash.booking_window()
        bookings = []
        session_mgr.ensure_logged_in()
        for day in days:
            squash.navigate_to_calendar(day, driver)
            daily_booking = day_reservation(day, full_name, driver)[0]
            if (daily_booking):
                bookings.append(daily_booking)
        bookings_dict = [booking.to_dict() for booking in bookings]
        perf_logger.log_perf_end("my_reservations", start_time)
        return bookings_dict
    except Exception as e:
        perf_logger.log_perf_end("my_reservations", start_time)
        # Propagate so callers (/reservations route, gpt tool executor) report the real error;
        # returning a (Response, 500) tuple here made their json.dumps() fail and hid the cause.
        raise


def day_reservation(date, name, driver):
    start_time = perf_logger.log_perf_start(f"day_reservation:{date}")
    try:
        columns = WebDriverWait(driver, 20).until(
            EC.presence_of_all_elements_located((By.CSS_SELECTOR, ".column.slots"))
        )
        columns.pop()
        for index, column in enumerate(columns):
            col_num = index+1
            try:
                slots = column.find_elements(By.CSS_SELECTOR, ".slot.match")
                for slot in slots:
                    title = slot.get_attribute("title")
                    if title and name in title:
                        slot_time = parse_slot_time(" - ", title)
                        booking = Booking(date, slot_time.strftime('%I:%M %p'), None, str(col_num))
                        print(f"Found a booking on {booking.date} at {booking.time} on Court {booking.court}")
                        perf_logger.log_perf_end(f"day_reservation:{date}", start_time)
                        return booking, slot
            except TimeoutException as e:
                print("No slot found")
            except NoSuchElementException as e:
                print(f"An  error occurred: {str(e)}")
        perf_logger.log_perf_end(f"day_reservation:{date}", start_time)
        return None, None
    except Exception as e:
        print(f"Error:{e}")
        perf_logger.log_perf_end(f"day_reservation:{date}", start_time)
        # Callers index/unpack the result, so returning None here crashed them with
        # "'NoneType' object is not subscriptable" and hid why (usually: not logged in).
        raise RuntimeError(
            f"calendar grid did not load for {date} ({type(e).__name__}: {str(e).strip() or 'no message'}); "
            f"url={driver.current_url}"
        ) from e


def delete_booking(data):
    start_time = perf_logger.log_perf_start("delete_booking")
    date = parser.parse(data.get("date")).strftime("%Y-%m-%d")
    if date:
        try:
            session_mgr = SessionManager.get_instance()
            sb = session_mgr.get_driver()  # Returns SB instance
            driver = sb.driver  # Get underlying selenium driver
            load_dotenv()
            full_name=os.getenv('full_name')
            session_mgr.ensure_logged_in()
            squash.navigate_to_calendar(date, driver)
            print("got here")
            booking, slot = day_reservation(date, full_name, driver)
            wait = WebDriverWait(driver, 5)
            if slot:
                success, message = delete_slot(driver, slot)
                booking.success = success
                booking.status = message
            if booking:
                print(f"Booking status:{booking.status} of booking on {booking.date} at {booking.time} for court {booking.court}")
                response = json.dumps(booking.to_dict())
                perf_logger.log_perf_end("delete_booking", start_time)

                # Return appropriate HTTP code
                if booking.success:
                    return response, 200
                else:
                    # Toast error or delete element issue (business rule violation)
                    return response, 409
            else:
                # Booking not found
                perf_logger.log_perf_end("delete_booking", start_time)
                return ({"status": "error", "message": "slot not found"}), 404
        except Exception as e:
            perf_logger.log_perf_end("delete_booking", start_time)
            return ({"status": "error", "message": str(e)}), 500
        


def delete_slot(driver, slot):
    start_time = perf_logger.log_perf_start("delete_slot")
    wait = WebDriverWait(driver, 5)
    driver.execute_script("arguments[0].click();", slot)
    booking_listener = BookingListener(driver)
    try:
        # Click delete button
        delete_button = wait.until(
            EC.element_to_be_clickable((
                By.XPATH,
                "//button[contains(@class, 'mat-mdc-raised-button')][.//span[normalize-space()='Delete']]"
            ))
        )
        driver.execute_script("arguments[0].click();", delete_button)

        # Click confirmation button
        confirm_button = wait.until(
            EC.element_to_be_clickable((
                By.XPATH,
                "//button[contains(@class, 'mat-mdc-raised-button')][.//span[normalize-space()='Yes']]"
            ))
        )
        driver.execute_script("arguments[0].click();", confirm_button)

        # Check for error toasts
        try:
            status = booking_listener.confirm()
            perf_logger.log_perf_end("delete_slot", start_time)
            return True, "Cancellation Confirmed"
        except ToastError as e:
            perf_logger.log_perf_end("delete_slot", start_time)
            return False, e.toast_text
        except TimeoutException:
            perf_logger.log_perf_end("delete_slot", start_time)
            return True, "Cancellation successful"
    except (NoSuchElementException, TimeoutException) as e:
        error_type = "not found" if isinstance(e, NoSuchElementException) else "timeout"
        print(f"Delete element {error_type}: {str(e)}")
        perf_logger.log_perf_end("delete_slot", start_time)
        return False, f"Delete element {error_type}"
    except Exception as e:
        print(f"Error with delete element: {e}")
        perf_logger.log_perf_end("delete_slot", start_time)
        return False, str(e)
    

