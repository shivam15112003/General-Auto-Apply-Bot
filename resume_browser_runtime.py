"""Bounded resume-browser startup with explicit ownership of Chrome."""

import os
import io
import signal
import subprocess
from contextlib import contextmanager
from pathlib import Path
import re
import time

from selenium import webdriver
from chromedriver_pin import resolve_working_chromedriver


STARTUP_EXIT_CODE = 78


class ResumeBrowserStartupError(RuntimeError):
    pass


@contextmanager
def ignore_shutdown_signals():
    previous = {}
    for name in ('SIGINT', 'SIGBREAK'):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                previous[sig] = signal.signal(sig, signal.SIG_IGN)
            except (ValueError, OSError):
                pass
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def stop_borrowed_driver_service(service):
    """Stop our local ChromeDriver without HTTP shutdown or closing shared Chrome."""
    process = getattr(service, 'process', None)
    try:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1.5)
    except (OSError, subprocess.TimeoutExpired):
        pass
    finally:
        streams = [getattr(service, 'log_output', None)]
        if process is not None:
            streams += [getattr(process, name, None) for name in ('stdin', 'stdout', 'stderr')]
        for stream in streams:
            if isinstance(stream, io.IOBase):
                try:
                    stream.close()
                except OSError:
                    pass


class ProfileLease:
    def __init__(self, directory):
        self.handle = None
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        handle = (path / '.resume_generator.lock').open('a+b')
        try:
            handle.seek(0)
            if not handle.read(1):
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise ResumeBrowserStartupError('Another resume generator is using this Chrome profile.') from exc
        self.handle = handle

    def close(self):
        if self.handle is not None:
            self.handle.close()
            self.handle = None


class ResumeChrome:
    def __init__(self, driver, *, owned, lease=None, tab=None, return_to=None):
        self._driver = driver
        self._owned = owned
        self._lease = lease
        self._closed = False
        self._tab = tab
        self._return_to = return_to

    def __getattr__(self, name):
        return getattr(self._driver, name)

    def __setattr__(self, name, value):
        if name in {'_driver', '_owned', '_lease', '_closed', '_tab', '_return_to'}:
            object.__setattr__(self, name, value)
        else:
            setattr(self._driver, name, value)

    def quit(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self._owned:
                self._driver.quit()
            else:
                try:
                    if self._tab and self._tab in self._driver.window_handles:
                        self._driver.switch_to.window(self._tab)
                        self._driver.close()
                    if self._return_to and self._return_to in self._driver.window_handles:
                        self._driver.switch_to.window(self._return_to)
                finally:
                    try:
                        self._driver.command_executor.close()
                    finally:
                        stop_borrowed_driver_service(self._driver.service)
        finally:
            if self._lease is not None:
                self._lease.close()


def start_resume_browser(options_factory, *, log_dir, attempts=2, environ=None,
                         sleep=time.sleep, isolate_tab=False):
    env = os.environ if environ is None else environ
    address = env.get('GEMINI_DEBUGGER_ADDRESS', '').strip()
    if address and not re.fullmatch(r'(?:127\.0\.0\.1|localhost):\d{1,5}', address):
        raise ResumeBrowserStartupError('Gemini debugger address must point to the local bot browser.')
    directory = Path(log_dir)
    directory.mkdir(parents=True, exist_ok=True)
    pinned = resolve_working_chromedriver()
    lease = None
    if not address:
        try:
            options = options_factory()
        except Exception as exc:
            raise ResumeBrowserStartupError('The persistent resume browser options could not be prepared.') from exc
        profile_args = [arg.split('=', 1)[1] for arg in options.arguments if arg.startswith('--user-data-dir=')]
        if len(profile_args) != 1:
            raise ResumeBrowserStartupError('A dedicated persistent Gemini profile is required.')
        try:
            lease = ProfileLease(profile_args[0])
        except ResumeBrowserStartupError:
            raise
        except OSError as exc:
            raise ResumeBrowserStartupError('The persistent resume profile cannot be opened.') from exc
    last = None
    try:
        for attempt in range(1, min(3, max(1, attempts)) + 1):
            if address:
                options = webdriver.ChromeOptions()
                options.debugger_address = address
            else:
                options = options_factory()
            log = directory / f'chromedriver_{time.time_ns()}_{attempt}.log'
            service_args = {'log_output': str(log), 'service_args': ['--verbose']}
            if pinned:
                service_args['executable_path'] = pinned
            service = webdriver.ChromeService(**service_args)
            driver = None
            tab = return_to = None
            try:
                print(f'[docs-browser] Connecting ({attempt}/{min(3, max(1, attempts))}); diagnostic={log}', flush=True)
                driver = webdriver.Chrome(options=options, service=service)
                if address and isolate_tab:
                    return_to = driver.current_window_handle
                    driver.switch_to.new_window('tab')
                    tab = driver.current_window_handle
                driver.set_page_load_timeout(30)
                driver.set_script_timeout(15)
                print('[docs-browser] ' + ('Attached to the bot Gemini browser; parent ownership retained.' if address else 'Started isolated persistent Chrome.'), flush=True)
                return ResumeChrome(driver, owned=not bool(address), lease=lease, tab=tab, return_to=return_to)
            except Exception as exc:
                last = exc
                try:
                    if driver is not None:
                        ResumeChrome(driver, owned=not bool(address), tab=tab, return_to=return_to).quit()
                    else:
                        service.stop()
                except Exception:
                    pass
                message = str(exc).splitlines()[0][:220]
                print(f'[docs-browser] Startup attempt {attempt} failed: {message}; diagnostic={log}', flush=True)
                if attempt < min(3, max(1, attempts)):
                    sleep(0.5)
        action = 'The bot Gemini browser must be running and reachable.' if address else 'The dedicated resume profile may already be open or Chrome could not start.'
        raise ResumeBrowserStartupError(f'{action} Startup stopped after bounded retries. Diagnostics: {directory}') from last
    except BaseException as exc:
        if lease is not None:
            lease.close()
        if isinstance(exc, Exception) and not isinstance(exc, ResumeBrowserStartupError):
            raise ResumeBrowserStartupError(f'Resume Chrome startup failed. Diagnostics: {directory}') from exc
        raise
