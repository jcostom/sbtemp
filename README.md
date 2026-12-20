# sbtemp

## Controlling a Kasa Smart Plug using data from a SwitchBot Meter

This came about from a conversation with a friend. His laundry room doesn't have a heat source and so naturally, with NJ winters, it gets cold. So, this is a container wrapped around a Python script that uses the SwitchBot REST API to read temperature (and relative humidity, because why not - it's there, may as well), looks at day vs night schedules for pre-defined temp ranges, and decides whether or not to activate a small relatively low-power heater connected to the Kasa smart plug.

I know, never connect those to smart plugs. This space heater is small and draws far less power than the plug is rated for. In his case, he's using a Kasa KP115, which is rated for 1800W, which is 15A @ 120V. Given that the most power we've seen this thing suck out of the wall is 560W, we feel pretty safe with it.

For an added bonus and general showing off, we're stuffing the data into InfluxDB and making pretty graphs of temperature, humidity, and power use. What can I say? I'm a data nerd.

To bring this thing online, first setup an InfluxDB instance. I used InfluxDB 2.1, and the code is written for the Influx 2.0 API, so bear that in mind. In other words, don't stand up InfluxDB 1.something and wonder why it's not working. It still runs great, even on InfluxDB 2.6, as of Dec 2022.

Next, fill in the various variables in the docker-compose file for sbtemp and launch the container. You can do it from the CLI, or the way I do, from inside Portainer. You do you.

In case it isn't obvious - if you don't want different night and day temp ranges, just make the values the same. In other words, make nightLow = dayLow and nightHigh = dayHigh.

## Plugs and firmware (3.3.0)

As of 3.3.0, sbtemp uses current python-kasa (0.13). It talks to the plug directly on your LAN; nothing goes through TP-Link's cloud.

- Plugs on older firmware (the original, unauthenticated local protocol) work with no extra settings, same as before.
- Plugs on newer firmware, and Tapo plugs, use TP-Link's newer authenticated local protocol. For those, also pass KASA_USERNAME and KASA_PASSWORD (your TP-Link / Kasa app login).
- A plug without energy monitoring works too; the `power` field is just left out of InfluxDB.

## Settings

- PLUG_IP (required): the plug's address.
- TOKEN / SECRET (required): your SwitchBot API token and secret, from the SwitchBot app.
- SENSOR (required): the SwitchBot Meter's device ID.
- MOTION_UP / MOTION_DOWN (required): the two SwitchBot motion sensors' device IDs.
- INFLUX_URL, INFLUX_TOKEN, INFLUX_ORG, INFLUX_BUCKET, INFLUX_MEASUREMENT (required): where the readings go.
- DAY_LOW / DAY_HIGH, NIGHT_LOW / NIGHT_HIGH (degrees F, defaults 65 / 69 and 62 / 66): on below LOW, off above HIGH.
- NIGHT_BEGIN / NIGHT_END (like `22:00` and `06:00`): when the night range applies. Leave both out to use the day range all the time.
- PRESENCE_TIMEOUT (seconds, default 1800): with no motion for this long, the house counts as empty and the heater stays off.
- PRESENCE_CHECK_INTERVAL (seconds, default 30): how often to check the motion sensors.
- TEMP_READ_INTERVAL (seconds, default 300): how often to read the meter, record it and decide on the heater.
- KASA_USERNAME / KASA_PASSWORD: only for plugs on newer firmware, see above.
- DEBUG=1 for more detail in the logs.

SwitchBot allows 10,000 API calls a day. Each motion check uses two (one per sensor) and each temperature reading one, so the defaults use about 6,000. sbtemp warns at startup if your intervals would go over.

If the meter, the plug or InfluxDB can't be reached, sbtemp logs a warning and tries again next time instead of exiting. If a motion sensor can't be read, it counts as motion, so an outage doesn't turn the heat off.

## Health check

The image has a Docker HEALTHCHECK: the container shows as `unhealthy` if it hasn't read the temperature successfully for 2 x TEMP_READ_INTERVAL plus 5 minutes.
