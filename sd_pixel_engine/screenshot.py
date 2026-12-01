import logging
import os
from time import sleep as  time_sleep, perf_counter as time_perf_counter
import logging
import platform
import signal
import json
import shutil
from mss import mss

from pathlib import Path
from datetime import datetime, time, timedelta, timezone
from glob import glob

from PIL import Image
import requests
import subprocess

from sd_pixel_engine.utils import get_image_name_to_utc, add_second_to_utc, capture_active_window_screenshot, get_image_name_to_utc_dt,capture_fullscreen
from sd_pixel_engine.const import INTERVAL, SCREENSHOT_FOLDER, SCREENSHOT_FOLDER_USER
from sd_main.sd_desktop.monitor import stop_process, get_running_process_id
from sd_core.server_discovery import get_active_server_url


os.environ.pop('HTTP_PROXY', None)
os.environ.pop('HTTPS_PROXY', None)

logger = logging.getLogger(__name__)

class ScreenShot:
    def __init__(self, server_url, user_id, start_time=time(0, 0), 
                 end_time=time(23, 59), times_per_hour=1, 
                 days=[0,1,2,3,4], is_idle_screenshot=False,
                 is_ocr_text_enabled=True,):
        """
        server_url: URL to POST screenshots
        start_time, end_time: datetime.time objects (default 8:00 AM - 5:00 PM)
        times_per_hour: number of screenshots per hour (default 7)
        days: allowed weekdays (0=Mon, ..., 4=Fri by default)
        """
        base_url = get_active_server_url()

        self.user_id = user_id
        self.start_time = start_time
        self.end_time = end_time
        self.server_url = server_url if server_url else f"{base_url}/screenshot/"
        self.times_per_hour = times_per_hour
        self.days = days
        self.is_idle_screenshot = is_idle_screenshot
        self.interval = 3600 / times_per_hour  # seconds between screenshots
        self.is_ocr_text_enabled = is_ocr_text_enabled
    
    def _next_run_datetime(self, now: datetime) -> datetime:
        """
        Always returns the next valid execution datetime,
        correctly handling cross-midnight schedules forever.
        """
        interval = timedelta(seconds=self.interval)

        today_start = datetime.combine(now.date(), self.start_time)
        today_end = datetime.combine(now.date(), self.end_time)

        # Handle cross-midnight window
        if today_end <= today_start:
            today_end += timedelta(days=1)

        # If before start → first slot
        if now < today_start:
            return today_start    

        if today_start <= now <= today_end:
            elapsed = (now - today_start).total_seconds()
            slots_passed = int(elapsed // self.interval) + 1
            return today_start + slots_passed * interval

        # After window → next day's first slot
        next_day = now.date() + timedelta(days=1)
        return datetime.combine(next_day, self.start_time)
    
    def _is_within_time_window(self, now: time) -> bool:
        if self.end_time > self.start_time:
            return self.start_time <= now <= self.end_time
        else:
            # Cross-midnight window
            return now >= self.start_time or now <= self.end_time
    
    def _log_today_schedule(self, now: datetime):
        slots = []

        current = datetime.combine(now.date(), self.start_time)
        today_end = datetime.combine(now.date(), self.end_time)

        # cross-midnight
        if self.end_time <= self.start_time:
            today_end += timedelta(days=1)

        interval = timedelta(seconds=self.interval)

        while current <= today_end:
            slots.append(current.strftime("%H:%M:%S"))
            current += interval

        # logger.info(f"Times => {slots}")
    
    def run_old(self):
        logger.info("Screenshot scheduler started (cross-midnight safe)")

        last_logged_date = None

        while True:
            now = datetime.now()

            # Determine schedule day (cross-midnight safe)
            schedule_day = now.date()
            if now.date() != last_logged_date:
                last_logged_date = now.date()
                self._log_today_schedule(now)

            if self.end_time <= self.start_time and now.time() <= self.end_time:
                schedule_day -= timedelta(days=1)

            if schedule_day.weekday() not in self.days:
                logger.info("Schedule day not allowed. Sleeping until next day.")
                screenshot_pid = get_running_process_id("sd-pixel-engine")
                stop_process(screenshot_pid)
                break

            next_run = self._next_run_datetime(now)
            logger.info(f"next run => {next_run}")

            while True:
                now = datetime.now()

                if now >= next_run:
                    break

                start_time = time_perf_counter()
                self._take_screenshot_30_seconds()
                duration = time_perf_counter() - start_time

                # logger.info(f"Screenshot took {duration:.4f} seconds")

                # sleep only remaining time in interval
                # sleep_time = max(0, INTERVAL - duration)
                # logger.info(f"sleep_time INTERVAL {sleep_time} seconds")
                time_sleep(INTERVAL)

            self._scheduled_job()
    
    def run(self):
        logger.info("Screenshot scheduler started (cross-midnight safe)")

        last_logged_date = None

        while True:
            now = datetime.now()

            # Determine schedule day (cross-midnight safe)
            schedule_day = now.date()
            if now.date() != last_logged_date:
                last_logged_date = now.date()
                self._log_today_schedule(now)

            if self.end_time <= self.start_time and now.time() <= self.end_time:
                schedule_day -= timedelta(days=1)

            if schedule_day.weekday() not in self.days:
                logger.info("Schedule day not allowed. Sleeping until next day.")
                screenshot_pid = get_running_process_id("sd-pixel-engine")
                stop_process(screenshot_pid)
                break

            next_run = self._next_run_datetime(now)
            logger.info(f"next run => {next_run}")

            # บล็อกดักจับเครื่องตื่น: ถ้าตื่นมาแล้วเวลาปัจจุบันเลยเป้าหมายไปแล้ว ให้ข้ามลูปย่อยทันที
            if now >= next_run:
                logger.warning(f"System wake up or lag detected in run(). Re-aligning target from {next_run.strftime('%H:%M:%S')}...")
                # บังคับหลุดลูปย่อยเพื่อไปรันคำสั่งกำหนดเวลาใหม่ในรอบถัดไป
            
            else:
                # วนลูปถ่ายรูปย่อยทุกๆ 30 วินาที ตราบใดที่เวลาจริงยังไม่ถึงเป้าหมายรอบใหญ่
                while datetime.now() < next_run:
                    self._take_screenshot_30_seconds()
                    
                    # คำนวณเวลาที่เหลือจริง ณ วินาทีปัจจุบัน
                    remaining_seconds = (next_run - datetime.now()).total_seconds()
                    
                    # ถ้าหมดเวลาแล้ว หรือเวลาเดินเลยเป้าหมายไปแล้ว ให้หลุดลูปทันที
                    if remaining_seconds <= 0:
                        break
                        
                    # สั่งนอนสั้นๆ ตามค่า INTERVAL (เช่น 30 วินาที) หรือตามเวลาที่เหลือจริง
                    sleep_chunk = min(INTERVAL, remaining_seconds)
                    time_sleep(sleep_chunk)
          

            self._scheduled_job()


    def _sleep_until_next_day(self):
        tomorrow = datetime.combine(
            datetime.now().date() + timedelta(days=1),
            time(0, 0)
        )
        time_sleep((tomorrow - datetime.now()).total_seconds())

    # 2026-01-13 06:58:16.823000+00:00 UTC Time
    # 2026-01-13T06-58-16.823000Z.png
    def _take_screenshot_30_seconds_old(self, screenshot_folder=None):

        if screenshot_folder is None:
            screenshot_folder = SCREENSHOT_FOLDER_USER.format(user_id=self.user_id)

        if not os.path.isdir(screenshot_folder):
            os.makedirs(screenshot_folder)

        # Generate a timestamp for the filename
        utc_now = datetime.now(timezone.utc)
        timestamp = utc_now.strftime("%Y-%m-%dT%H-%M-%S.%fZ")

        output_file = f"{screenshot_folder}/{self.user_id}_{timestamp}.png"
        
        # Active window screenshot (3 conditions handled)
        capture_active_window_screenshot(output_file)
    
    def _take_screenshot_30_seconds_old(self, screenshot_folder=None):
        if screenshot_folder is None:
            screenshot_folder = SCREENSHOT_FOLDER_USER.format(user_id=self.user_id)
        os.makedirs(screenshot_folder, exist_ok=True)

        utc_now = datetime.now(timezone.utc)
        timestamp = utc_now.strftime("%Y-%m-%dT%H-%M-%S.%fZ")

        full_path = f"{screenshot_folder}/{self.user_id}_{timestamp}.png"
        active_path = f"{screenshot_folder}/{self.user_id}_{timestamp}_active.png"

        capture_fullscreen(full_path)
        capture_active_window_screenshot(active_path)

        return full_path, active_path
    
    def _take_screenshot_30_seconds(self, screenshot_folder=None):
        if screenshot_folder is None:
            screenshot_folder = SCREENSHOT_FOLDER_USER.format(user_id=self.user_id)
        os.makedirs(screenshot_folder, exist_ok=True)

        utc_now = datetime.now(timezone.utc)
        timestamp = utc_now.strftime("%Y-%m-%dT%H-%M-%S.%fZ")

        full_path = f"{screenshot_folder}/{self.user_id}_{timestamp}.png"
        active_path = f"{screenshot_folder}/{self.user_id}_{timestamp}_active.png"

        # 1. ลองแคปหน้าจอหลัก (Fullscreen)
        try:
            capture_fullscreen(full_path)
        except Exception as e:
            logger.warning(
                f"Mac Screen Locked / Sleep - Fullscreen capture skipped: {e}"
            )
            # เคลียร์ไฟล์ขยะขนาด 0 byte (ถ้ามี)
            if os.path.exists(full_path):
                try:
                    os.remove(full_path)
                except OSError:
                    pass
            full_path = None

        # 2. ลองแคปหน้าต่างที่ใช้งานอยู่ (Active Window)
        try:
            capture_active_window_screenshot(active_path)
        except Exception as e:
            logger.warning(
                f"Mac Screen Locked / Sleep - Active window capture skipped: {e}"
            )
            # เคลียร์ไฟล์ขยะขนาด 0 byte (ถ้ามี)
            if os.path.exists(active_path):
                try:
                    os.remove(active_path)
                except OSError:
                    pass
            active_path = None

        return full_path, active_path

    def _scheduled_job(self):
        try:        
            now_time = datetime.now().time().replace(second=0, microsecond=0)
            logger.info(f"now_time {now_time}")
            if not self._is_within_time_window(now_time):               
                logger.warning(f"Job triggered outside of schedule time: {now_time}")
                screenshot_pid = get_running_process_id("sd-pixel-engine")
                stop_process(screenshot_pid)
                return
            
            logger.info("Scheduled screenshot triggered")
            # capture_time =  datetime.now(timezone.utc)

            screenshot_path, event_id = self.get_image_path_and_event_id()
            if not screenshot_path:
                logger.info("Skipping this scheduled cycle because no new screenshots are available.")
                return 
            
            # logger.error(f"[DEBUG BEFORE PARSE] screenshot_path => {screenshot_path}")
            capture_time = get_image_name_to_utc_dt(screenshot_path)
            payload = {
                'file_location': screenshot_path,
                'is_idle_screenshot': self.is_idle_screenshot,
                'created_at': capture_time.isoformat(),
                'event_id': event_id,
                'is_ocr_text_enabled': self.is_ocr_text_enabled,
            }         

            response = requests.post(self.server_url, json=payload)
            response.raise_for_status() # Raise an exception for bad status codes
            # logger.info(f"Upload response time_specific => {response.json()}")

        except requests.exceptions.RequestException as req_e:
            logger.error(f"Error during API request: {req_e}")
        except Exception as e:
            logger.error(f"Error in scheduled job: {e}") 
    
    def get_image_path_and_event_id(self):
        screenshot_folder_user = SCREENSHOT_FOLDER_USER.format(user_id=self.user_id)
        filename_list = [
            f for f in glob(os.path.join(screenshot_folder_user, "*.png"))
            if not f.endswith("_active.png")
        ]
        filename_list_tmp = sorted(
            [f for f in filename_list if "_active" not in os.path.basename(f)],
            reverse=False
        )
        # # GUARD CLAUSE: Handle empty list when screen is locked or system is idle.
        # # Prevents IndexError: list index out of range when accessing filename_list_tmp[-1].
        if not filename_list_tmp:
            logger.warning("No screenshot files found. System might be idle or screen locked.")
            # Clean up any leftover or orphaned files to maintain folder state
            for remaining_file in filename_list:
                try:
                    os.remove(remaining_file)
                except Exception as e:
                    logger.error(f"Failed to remove residual file: {e}")
            return "", ""
    
        # Determine time range from available files safely
        if len(filename_list_tmp) == 1: 
            start_time = get_image_name_to_utc(filename_list_tmp[0])
            end_time = get_image_name_to_utc(filename_list_tmp[0])
        else:
            start_time = get_image_name_to_utc(filename_list_tmp[0])
            end_time = get_image_name_to_utc(filename_list_tmp[-1])
    
        payload = {
            'start_time': start_time,
            'end_time': end_time,                
        }
    
        logger.info(f"screenshot time range => {payload}")
        response = requests.post(self.server_url + "get_event_time_range", json=payload)
        response.raise_for_status()
    
        response_result_tmp = response.json()
        response_result = json.loads(response_result_tmp["result"])
    
        if not os.path.isdir(SCREENSHOT_FOLDER):
            os.makedirs(SCREENSHOT_FOLDER)
    
        screenshot_to_events = []
        if response_result:
            for tmp_file in filename_list_tmp:
                file_utc_time = get_image_name_to_utc(tmp_file)
                for row in response_result:
                    start_time, end_time = add_second_to_utc(row.get('timestamp'), row.get('duration'))
                    if start_time <= file_utc_time <= end_time:
                        tmp_dict = {}
                        tmp_dict[tmp_file] = row
                        screenshot_to_events.append(tmp_dict)
            # Fallback condition if screenshots exist but do not match the API time range
            if not screenshot_to_events:
                logger.info("No screenshot matched event range. Fallback to last event.")
    
                last_event = response_result[-1]
                tmp_file = filename_list_tmp[-1]
    
                screenshot_path = os.path.join(SCREENSHOT_FOLDER, Path(tmp_file).name)
                shutil.copy2(tmp_file, screenshot_path)
    
                active_src = tmp_file.replace(".png", "_active.png")
                active_dst = screenshot_path.replace(".png", "_active.png")
    
                if os.path.exists(active_src):
                    shutil.copy2(active_src, active_dst)
                else:
                    logger.error(f"[ACTIVE MISSING BEFORE COPY] {active_src}")
    
                for tmp_file_data in filename_list_tmp:
                    os.remove(tmp_file_data)
                    active_file = tmp_file_data.replace(".png", "_active.png")
                    if os.path.exists(active_file):
                        os.remove(active_file)
    
                return screenshot_path, last_event.get("id")
            # Optimal matching scenario based on max duration
            max_row = max(reversed(screenshot_to_events), key=lambda x: list(x.values())[0]['duration'])
            tmp_file = list(max_row.keys())[0]
            screenshot_path = os.path.join(SCREENSHOT_FOLDER, Path(tmp_file).name)
            shutil.copy2(tmp_file, screenshot_path)
    
            active_src = tmp_file.replace(".png", "_active.png")
            active_dst = screenshot_path.replace(".png", "_active.png")
    
            if os.path.exists(active_src):
                shutil.copy2(active_src, active_dst)
            else:
                logger.error(f"[ACTIVE MISSING BEFORE COPY] {active_src}")
    
            for tmp_file_data in filename_list_tmp:
                os.remove(tmp_file_data)
                active_file = tmp_file_data.replace(".png", "_active.png")
                if os.path.exists(active_file):
                    os.remove(active_file)
    
            logger.info(f"event_id => {list(max_row.values())[0].get('id')}")
            return screenshot_path, list(max_row.values())[0].get('id')
    
        else: 
            # Fallback logic for when response_result from server is completely empty
            tmp_file = filename_list_tmp[-1]
            screenshot_path = os.path.join(SCREENSHOT_FOLDER, Path(tmp_file).name)
            shutil.copy2(tmp_file, screenshot_path)
    
            active_src = tmp_file.replace(".png", "_active.png")
            active_dst = screenshot_path.replace(".png", "_active.png")
    
            if os.path.exists(active_src):
                shutil.copy2(active_src, active_dst)
            else:
                logger.error(f"[ACTIVE MISSING BEFORE COPY] {active_src}")
    
            for tmp_file_data in filename_list_tmp:
                os.remove(tmp_file_data)
                active_file = tmp_file_data.replace(".png", "_active.png")
                if os.path.exists(active_file):
                    os.remove(active_file)
            logger.info(f"idle time screenshot_path => {screenshot_path}")
            logger.info(f"idle time event_id => {response_result_tmp.get('event_id')}")
            return screenshot_path, response_result_tmp.get('event_id')
    

    # Always Option Tracking Interval
    
    def _next_anchored_time(self, now: datetime) -> datetime:
        
        interval = timedelta(seconds=3600 / self.times_per_hour)

        today_start = datetime.combine(now.date(), self.start_time)

        # If started before today's start_time
        if now < today_start:
            return today_start

        elapsed = now - today_start
        intervals_passed = int(elapsed.total_seconds() // interval.total_seconds()) + 1

        return today_start + interval * intervals_passed


    def run_always_old(self):
        logger.info(
            f"Anchored mode: {self.times_per_hour} screenshots/hour "
            f"(every {int(3600 / self.times_per_hour)} seconds)"
        )

        next_run = self._next_anchored_time(datetime.now())
        logger.info(f"First anchored screenshot at {next_run.strftime('%H:%M:%S')}")

        while True:
            screenshot_path = None
            event_id = None
            try:
                now = datetime.now()
                # if next_run <= now:
                #     logger.warning(f"System wake up or lag detected. Re-aligning target time from {next_run.strftime('%H:%M:%S')}...")
                #     next_run = self._next_anchored_time(now)
    
                sleep_seconds = (next_run - now).total_seconds()

                while sleep_seconds > 0:
                    self._take_screenshot_30_seconds()
                    sleep_chunk = min(INTERVAL, sleep_seconds)
                    time_sleep(sleep_chunk)
                    sleep_seconds -= sleep_chunk

                    # if datetime.now() >= next_run:
                    #     break

                logger.info("Taking anchored screenshot")
                screenshot_path, event_id = self.get_image_path_and_event_id()
                # logger.debug(f"screenshot_path DEBUG => {screenshot_path}")

                # Safely skip execution if empty paths are returned due to locked screens
                if not screenshot_path:
                    logger.info("Skipping this cycle because no new screenshots are available.")
                    next_run += timedelta(seconds=3600 / self.times_per_hour)
                    continue

                # Parsing issues (ValueError/IndexError) might happen here if filename structures drift
                try:
                    capture_time = get_image_name_to_utc_dt(screenshot_path)
                    payload = {
                        "file_location": screenshot_path,
                        "is_idle_screenshot": self.is_idle_screenshot,
                        "created_at": capture_time.isoformat(),
                        "event_id": event_id,
                        "is_ocr_text_enabled": self.is_ocr_text_enabled,
                    }

                    response = requests.post(self.server_url, json=payload)
                    response.raise_for_status()
                except Exception as parse_or_api_error:
                    logger.error(f"Failed to process or upload this cycle: {parse_or_api_error}")

                # Normal operation progression path
                next_run += timedelta(seconds=3600 / self.times_per_hour)
                logger.info(f"Second anchored screenshot at {next_run.strftime('%H:%M:%S')}")

                if next_run <= datetime.now():
                    next_run = self._next_anchored_time(datetime.now())

            except requests.exceptions.RequestException as req_e:
                logger.error(f"API error: {req_e}")
                time_sleep(10)
                # Re-align next_run forward to avoid looping infinitely on server down-time
                next_run = self._next_anchored_time(datetime.now())

            except Exception as e:
                logger.error(f"Anchored scheduler error: {e}")
                time_sleep(10)
                # CRITICAL FIX: Forces next_run into the future on any unexpected crash
                # This completely breaks the 10-second rapid error loop behavior.
                next_run = self._next_anchored_time(datetime.now())

            # finally:
            #     # Final safety check to realign targets during runtime slippage or system sleep events
            #     if next_run <= datetime.now():
            #         next_run = self._next_anchored_time(datetime.now())
    
    def run_always(self):
        logger.info(
            f"Anchored mode: {self.times_per_hour} screenshots/hour "
            f"(every {int(3600 / self.times_per_hour)} seconds)"
        )

        next_run = self._next_anchored_time(datetime.now())
        logger.info(f"First anchored screenshot at {next_run.strftime('%H:%M:%S')}")

        while True:
            screenshot_path = None
            event_id = None
            try:
                now = datetime.now()
                
                # 1. ปลดล็อก Comment: ดักจับตอนเครื่องตื่น (Wake up / Lag)
                # ถ้าเวลาปัจจุบันมันเลยเป้าหมายไปแล้ว ให้รีเซ็ตเป้าหมายใหม่ทันที
                if next_run <= now:
                    logger.warning(f"System wake up or lag detected. Re-aligning target time from {next_run.strftime('%H:%M:%S')}...")
                    next_run = self._next_anchored_time(now)
    
                # 2. ปรับ Inner Loop: เช็กจากเวลาจริง (datetime.now()) แทนการเอาตัวแปรมาลบเลข
                while datetime.now() < next_run:
                    self._take_screenshot_30_seconds()
                    
                    # คำนวณเวลาที่เหลือจริง ณ วินาทีปัจจุบัน
                    remaining_seconds = (next_run - datetime.now()).total_seconds()
                    
                    # ถ้าหมดเวลาแล้ว หรือค่าติดลบ (แปลว่าเลยเวลา) ให้หลุดลูปย่อยเพื่อไปถ่ายภาพหลักทันที
                    if remaining_seconds <= 0:
                        break
                        
                    # คำนวณเวลานอน โดยอิงจากเวลาที่เหลือ (ไม่เกิน INTERVAL)
                    sleep_chunk = min(INTERVAL, remaining_seconds)
                    time_sleep(sleep_chunk)

                logger.info("Taking anchored screenshot")
                screenshot_path, event_id = self.get_image_path_and_event_id()

                # Safely skip execution if empty paths are returned due to locked screens
                if not screenshot_path:
                    logger.info("Skipping this cycle because no new screenshots are available.")
                    next_run += timedelta(seconds=3600 / self.times_per_hour)
                    
                    # เพิ่มกันเหนียว: ถ้าบวกไปแล้วยังน้อยกว่าเวลาปัจจุบันอีก (เช่น หลับไปนานมาก) ให้จัดคิวใหม่
                    if next_run <= datetime.now():
                        next_run = self._next_anchored_time(datetime.now())
                    continue

                # Parsing issues (ValueError/IndexError) might happen here if filename structures drift
                try:
                    capture_time = get_image_name_to_utc_dt(screenshot_path)
                    payload = {
                        "file_location": screenshot_path,
                        "is_idle_screenshot": self.is_idle_screenshot,
                        "created_at": capture_time.isoformat(),
                        "event_id": event_id,
                        "is_ocr_text_enabled": self.is_ocr_text_enabled,
                    }

                    response = requests.post(self.server_url, json=payload)
                    response.raise_for_status()
                except Exception as parse_or_api_error:
                    logger.error(f"Failed to process or upload this cycle: {parse_or_api_error}")

                # Normal operation progression path
                next_run += timedelta(seconds=3600 / self.times_per_hour)
                logger.info(f"Second anchored screenshot at {next_run.strftime('%H:%M:%S')}")

                if next_run <= datetime.now():
                    next_run = self._next_anchored_time(datetime.now())

            except requests.exceptions.RequestException as req_e:
                logger.error(f"API error: {req_e}")
                time_sleep(10)
                # Re-align next_run forward to avoid looping infinitely on server down-time
                next_run = self._next_anchored_time(datetime.now())

            except Exception as e:
                logger.error(f"Anchored scheduler error: {e}")
                time_sleep(10)
                # CRITICAL FIX: Forces next_run into the future on any unexpected crash
                # This completely breaks the 10-second rapid error loop behavior.
                next_run = self._next_anchored_time(datetime.now())

    def cleanup_old_screenshots(self):
            screenshot_folder = SCREENSHOT_FOLDER_USER.format(user_id=self.user_id)

            if not os.path.isdir(screenshot_folder):
                return

            now = datetime.now(timezone.utc)

            today_start = datetime.combine(
                now.date(),
                self.start_time,
                tzinfo=timezone.utc
            )

            elapsed = (now - today_start).total_seconds()
            slots_passed = int(elapsed // self.interval)

            slot_start = today_start + timedelta(seconds=slots_passed * self.interval)
            logger.info(f"slot_start {slot_start}")

            files = [
                f for f in glob(os.path.join(screenshot_folder, "*.png"))
                if not f.endswith("_active.png")
]

            for f in files:
                shot_time = get_image_name_to_utc_dt(f)

                if shot_time < slot_start:
                    os.remove(f)
                    # logger.info(f"delete old screenshot {f}") 
