#!/usr/bin/env python3
"""sbtemp - run a heater on a Kasa plug from a SwitchBot Meter's temperature,
on a day/night schedule, and only while SwitchBot motion sensors see people."""

import asyncio
import hmac
import logging
import os
import secrets
import signal
import sys
import time
from base64 import b64encode
from hashlib import sha256

import requests
from influxdb_client import InfluxDBClient
from influxdb_client.client.write_api import SYNCHRONOUS
from kasa import (AuthenticationError, Credentials, Device, DeviceConfig,
                  Discover, KasaException, Module)

VER = '3.3.0'
UA_STRING = f'sbtemp.py/{VER}'
HEARTBEAT = '/tmp/sbtemp.heartbeat'
SWITCHBOT_URL = 'https://api.switch-bot.com/v1.1/devices/{}/status'
SWITCHBOT_DAILY_LIMIT = 10_000  # API calls per day
HTTP_TIMEOUT = (5, 30)  # (connect, read) seconds for SwitchBot
INFLUX_TIMEOUT = 30_000  # milliseconds
PLUG_TIMEOUT = 10        # seconds for each plug request

logger = logging.getLogger('sbtemp')


# --- Configuration ---

def env(name: str, default: str = '') -> str:
    return os.getenv(name) or default


def env_flag(name: str) -> bool:
    return env(name, default='0') not in ('0', 'false', 'False', 'no')


def parse_hhmm(name: str, value: str) -> str:
    """'6:00' or '06:00' -> '06:00', so times compare correctly as strings."""
    try:
        return time.strftime('%H:%M', time.strptime(value, '%H:%M'))
    except ValueError:
        raise ValueError(f'{name} must be a time like 22:00, not {value!r}')


def load_settings() -> dict:
    s = {
        'plug_ip': env('PLUG_IP'),
        'kasa_username': env('KASA_USERNAME'),
        'kasa_password': env('KASA_PASSWORD'),
        'token': env('TOKEN'),
        'secret': env('SECRET'),
        'sensor': env('SENSOR'),
        'motion_up': env('MOTION_UP'),
        'motion_down': env('MOTION_DOWN'),
        'influx_url': env('INFLUX_URL'),
        'influx_token': env('INFLUX_TOKEN'),
        'influx_org': env('INFLUX_ORG'),
        'influx_bucket': env('INFLUX_BUCKET'),
        'influx_measurement': env('INFLUX_MEASUREMENT'),
        'night_begin': env('NIGHT_BEGIN'),
        'night_end': env('NIGHT_END'),
    }
    optional = ('kasa_username', 'kasa_password', 'night_begin', 'night_end')
    missing = [n.upper() for n, v in s.items() if not v and n not in optional]
    if missing:
        raise ValueError(f'{", ".join(missing)} must be set')
    if bool(s['kasa_username']) != bool(s['kasa_password']):
        raise ValueError('set both KASA_USERNAME and KASA_PASSWORD, or neither')

    if bool(s['night_begin']) != bool(s['night_end']):
        raise ValueError('set both NIGHT_BEGIN and NIGHT_END, or neither')
    if s['night_begin']:
        s['night_begin'] = parse_hhmm('NIGHT_BEGIN', s['night_begin'])
        s['night_end'] = parse_hhmm('NIGHT_END', s['night_end'])
    else:
        logger.info('NIGHT_BEGIN / NIGHT_END not set; using the day range all the time.')

    try:
        for name, default in (('DAY_LOW', '65'), ('DAY_HIGH', '69'),
                              ('NIGHT_LOW', '62'), ('NIGHT_HIGH', '66')):
            s[name.lower()] = float(env(name, default=default))
        for name, default in (('PRESENCE_TIMEOUT', '1800'),
                              ('PRESENCE_CHECK_INTERVAL', '30'),
                              ('TEMP_READ_INTERVAL', '300')):
            s[name.lower()] = int(env(name, default=default))
    except ValueError as e:
        raise ValueError(f'temperatures must be numbers, times in seconds integers ({e})')
    for period in ('day', 'night'):
        if s[f'{period}_low'] > s[f'{period}_high']:
            raise ValueError(f'{period.upper()}_LOW must not be greater than '
                             f'{period.upper()}_HIGH')
    for name in ('presence_check_interval', 'temp_read_interval'):
        if s[name] < 1:
            raise ValueError(f'{name.upper()} must be at least 1')

    calls = 86400 // s['presence_check_interval'] * 2 + 86400 // s['temp_read_interval']
    if calls > SWITCHBOT_DAILY_LIMIT:
        logger.warning(f'These intervals make about {calls} SwitchBot API calls a day; '
                       f'SwitchBot allows {SWITCHBOT_DAILY_LIMIT}. Raise '
                       'PRESENCE_CHECK_INTERVAL or TEMP_READ_INTERVAL.')
    return s


# --- SwitchBot ---

class SwitchBotError(Exception):
    """SwitchBot answered, but not with a usable reading."""


def switchbot_status(devid: str, secret: str, token: str) -> dict:
    nonce = secrets.token_urlsafe()
    t = str(int(round(time.time() * 1000)))
    sign = b64encode(hmac.new(secret.encode(), msg=f'{token}{t}{nonce}'.encode(),
                              digestmod=sha256).digest()).decode()
    r = requests.get(SWITCHBOT_URL.format(devid), timeout=HTTP_TIMEOUT,
                     headers={'Authorization': token, 't': t, 'sign': sign,
                              'nonce': nonce, 'User-Agent': UA_STRING})
    r.raise_for_status()
    data = r.json()
    # SwitchBot reports its own errors (bad device ID, daily limit, ...)
    # with HTTP 200 and a statusCode other than 100.
    if data.get('statusCode') != 100:
        raise SwitchBotError(f'SwitchBot statusCode {data.get("statusCode")}: '
                             f'{data.get("message")}')
    return data.get('body') or {}


def c2f(celsius: float) -> float:
    return (celsius * 9 / 5) + 32


def read_meter(devid: str, secret: str, token: str) -> tuple[float, float]:
    """(degrees F, relative humidity) from a SwitchBot Meter."""
    body = switchbot_status(devid, secret, token)
    try:
        return round(c2f(float(body['temperature'])), 1), float(body['humidity'])
    except (KeyError, TypeError, ValueError):
        raise SwitchBotError(f'no temperature/humidity in the reply: {body}')


def read_motion(devid: str, secret: str, token: str) -> bool:
    body = switchbot_status(devid, secret, token)
    if 'moveDetected' not in body:
        raise SwitchBotError(f'no moveDetected in the reply: {body}')
    return bool(body['moveDetected'])


# --- The plug ---

class Plug:
    """Keeps one connection to the plug, and reconnects after errors."""

    def __init__(self, host: str, username: str = '', password: str = ''):
        self.host = host
        self.credentials = Credentials(username, password) if username else None
        self.config: DeviceConfig | None = None  # what worked last time
        self.dev: Device | None = None

    async def _connect(self) -> Device:
        if self.config is not None:
            return await Device.connect(config=self.config)

        # Discovery works out which protocol the plug speaks: older firmware
        # uses the original local protocol, newer firmware (and Tapo) KLAP,
        # which needs your TP-Link account details.
        dev = None
        try:
            dev = await Discover.discover_single(self.host, credentials=self.credentials,
                                                 timeout=PLUG_TIMEOUT)
        except AuthenticationError:
            raise
        except KasaException as e:
            logger.debug(f'Discovery of {self.host} failed: {e}')
        if dev is None:
            # Discovery uses UDP, which some networks block. Fall back to
            # connecting directly with the original protocol.
            logger.debug(f'Connecting to {self.host} directly.')
            dev = await Device.connect(config=DeviceConfig(
                host=self.host, credentials=self.credentials, timeout=PLUG_TIMEOUT))
        return dev

    async def connect(self) -> Device:
        dev = await self._connect()
        try:
            await dev.update()
        except BaseException:
            await dev.disconnect()
            raise
        if self.config is None:
            logger.info(f'Connected to {dev.alias!r} ({dev.model}) at {self.host}.')
            if Module.Energy not in dev.modules:
                logger.info('This plug has no energy monitoring; power is not recorded.')
        self.config = dev.config
        self.dev = dev
        return dev

    async def disconnect(self) -> None:
        if self.dev is not None:
            try:
                await self.dev.disconnect()
            except Exception:
                pass
            self.dev = None

    async def read(self) -> tuple[bool, float | None]:
        """(is it on, watts or None if the plug can't measure power)"""
        if self.dev is None:
            dev = await self.connect()
        else:
            dev = self.dev
            await dev.update()
        watts = None
        if Module.Energy in dev.modules:
            watts = dev.modules[Module.Energy].current_consumption
        return dev.is_on, (None if watts is None else float(watts))

    async def turn_on(self) -> None:
        await (self.dev or await self.connect()).turn_on()

    async def turn_off(self) -> None:
        await (self.dev or await self.connect()).turn_off()


# --- InfluxDB ---

class Influx:
    def __init__(self, s: dict):
        self.s = s
        self.client = InfluxDBClient(url=s['influx_url'], token=s['influx_token'],
                                     org=s['influx_org'], timeout=INFLUX_TIMEOUT)
        self.write_api = self.client.write_api(write_options=SYNCHRONOUS)

    def write(self, fields: dict) -> None:
        self.write_api.write(bucket=self.s['influx_bucket'], record=[
            {'measurement': self.s['influx_measurement'], 'fields': fields}])

    def close(self) -> None:
        self.client.close()


# --- Health ---

def touch_heartbeat() -> None:
    try:
        with open(HEARTBEAT, 'w') as f:
            f.write(str(time.time()))
    except OSError:
        pass


def healthcheck() -> int:
    """Exit status for Docker's HEALTHCHECK: 0 if a temperature cycle
    finished recently."""
    try:
        interval = int(os.getenv('TEMP_READ_INTERVAL') or 300)
        age = time.time() - os.path.getmtime(HEARTBEAT)
    except (OSError, ValueError):
        return 1
    return 0 if age < 2 * interval + 300 else 1


# --- Main loop ---

def in_time_range(now: str, begin: str, end: str) -> bool:
    """Is HH:MM now within begin..end? The range may cross midnight."""
    if end < begin:
        return now >= begin or now <= end
    return begin <= now <= end


class Heater:
    def __init__(self, s: dict, plug: Plug):
        self.s = s
        self.plug = plug
        self.home = True
        # SwitchBot doesn't keep a motion history, so start as if someone
        # was just seen.
        self.motion_last_seen = time.monotonic()

    def check_motion(self) -> None:
        """Poll both motion sensors and note when someone was last seen."""
        seen = False
        for devid in (self.s['motion_up'], self.s['motion_down']):
            try:
                moved = read_motion(devid, self.s['secret'], self.s['token'])
                logger.debug(f'Motion sensor {devid} shows {moved}.')
            except (requests.RequestException, SwitchBotError) as e:
                # If a sensor can't be read, assume someone is there rather
                # than letting an outage turn the heat off.
                logger.warning(f'Could not read motion sensor {devid}: {e}')
                moved = True
            seen = seen or moved
        if seen:
            logger.debug('Motion detected; updating last seen.')
            self.motion_last_seen = time.monotonic()

    async def update(self, deg_f: float, is_on: bool) -> None:
        away = time.monotonic() - self.motion_last_seen >= self.s['presence_timeout']
        if away:
            if self.home:
                self.home = False
                logger.info('House shows empty, setting status to away')
            if is_on:
                await self.plug.turn_off()
                logger.info(f'Away: Change state to OFF, temp: {deg_f}')
            return

        if not self.home:
            self.home = True
            logger.info('House shows occupied, setting status to home')
        night = bool(self.s['night_begin']) and in_time_range(
            time.strftime('%H:%M'), self.s['night_begin'], self.s['night_end'])
        period = 'night' if night else 'day'
        low, high = self.s[f'{period}_low'], self.s[f'{period}_high']
        label = period.capitalize()
        if deg_f < low and not is_on:
            await self.plug.turn_on()
            logger.info(f'{label}: Change state to ON, temp: {deg_f}')
        elif deg_f > high and is_on:
            await self.plug.turn_off()
            logger.info(f'{label}: Change state to OFF, temp: {deg_f}')
        else:
            logger.debug(f'{label}: No change ({"ON" if is_on else "OFF"}), temp: {deg_f}')


async def temp_cycle(s: dict, plug: Plug, influx: Influx, heater: Heater) -> None:
    deg_f, rel_hum = await asyncio.to_thread(read_meter, s['sensor'], s['secret'], s['token'])
    is_on, watts = await plug.read()
    logger.debug(f'Read {deg_f}F, {rel_hum}% rH, plug {"on" if is_on else "off"}, '
                 f'{watts} W')

    fields = {'degF': deg_f, 'rH': rel_hum}
    if watts is not None:
        fields['power'] = watts
    try:
        await asyncio.to_thread(influx.write, fields)
    except Exception as e:  # a missed data point shouldn't stop the heater
        logger.warning(f'Could not write to InfluxDB: {e}')

    await heater.update(deg_f, is_on)


async def run(s: dict, stop: asyncio.Event) -> None:
    plug = Plug(s['plug_ip'], s['kasa_username'], s['kasa_password'])
    influx = Influx(s)
    heater = Heater(s, plug)
    next_temp_read = time.monotonic()  # read right away at startup

    # Motion is checked every PRESENCE_CHECK_INTERVAL; temperature is read,
    # recorded and acted on every TEMP_READ_INTERVAL.
    while not stop.is_set():
        try:
            await asyncio.to_thread(heater.check_motion)
            if time.monotonic() >= next_temp_read:
                next_temp_read = time.monotonic() + s['temp_read_interval']
                await temp_cycle(s, plug, influx, heater)
                touch_heartbeat()
        except (requests.RequestException, SwitchBotError) as e:
            logger.warning(f'Could not read the SwitchBot meter: {e}')
        except AuthenticationError as e:
            logger.warning(f'Plug rejected the login ({e}). '
                           'Check KASA_USERNAME / KASA_PASSWORD.')
            await plug.disconnect()
        except (KasaException, OSError, asyncio.TimeoutError) as e:
            logger.warning(f'Could not reach plug {s["plug_ip"]}: {e}')
            await plug.disconnect()
        except Exception:  # a bug; log it and keep running
            logger.exception('Unexpected error')
            await plug.disconnect()

        try:
            await asyncio.wait_for(stop.wait(), timeout=s['presence_check_interval'])
        except asyncio.TimeoutError:
            pass

    await plug.disconnect()
    influx.close()


async def amain(s: dict) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    # docker stop sends SIGTERM; finish cleanly instead of waiting to be killed.
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await run(s, stop)


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == '--healthcheck':
        return healthcheck()

    debug = env_flag('DEBUG')
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO,
                        format='[%(levelname)s] %(asctime)s %(message)s',
                        datefmt='[%d %b %Y %H:%M:%S %Z]')
    # Request and protocol chatter at DEBUG; keep it quiet so DEBUG=1 stays
    # readable, and so InfluxDB's debug output can't show its token.
    for name in ('urllib3', 'charset_normalizer', 'influxdb_client',
                 'reactivex', 'kasa', 'asyncio'):
        logging.getLogger(name).setLevel(logging.WARNING)

    logger.info(f'Startup: {UA_STRING}')
    try:
        s = load_settings()
    except ValueError as e:
        logger.error(f'Configuration error: {e}. Exiting.')
        return 1

    asyncio.run(amain(s))
    logger.info('Stopped.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
