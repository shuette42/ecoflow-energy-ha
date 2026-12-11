# Troubleshooting

<details>
<summary><b>No entities appearing</b></summary>

- Devices must be online in the EcoFlow app (cloud connections)
- Verify Access Key and Secret Key from the Developer Portal (Standard Mode)
- Check **Settings > System > Logs** for `ecoflow_energy`

</details>

<details>
<summary><b>Data not updating</b></summary>

- **Standard:** HTTP polls every ~30 s. Delta also gets MQTT push. Check credentials if no data.
- **Enhanced:** WSS auto-reconnects with new ClientID. Check logs for reconnect messages.
- **Local:** polls every 2 s. Check that no other Modbus client holds the inverter and that Modbus is still enabled.

</details>

<details>
<summary><b>Local connection: no data or unavailable</b></summary>

- Check the address, and that EcoFlow support has enabled Modbus on the inverter
- The inverter serves one Modbus client at a time. Another Modbus tool, or a second Modbus integration set up with a different host string, can lock this entry out
- After five failed reads in a row the entry goes unavailable
- More in [Connecting a PowerOcean locally over Modbus](powerocean-local-modbus.md#if-it-does-not-connect)

</details>

<details>
<summary><b>Devices stay unavailable and the log shows repeated reconnects</b></summary>

EcoFlow serves accounts from more than one region, and the server for your account is named in the credentials the integration fetches at sign-in. Versions before 1.17.0 ignored that and always used the European address, so an account served elsewhere was refused with nothing said about why: the connection opens, the server closes it again, and the cycle repeats.

If you see that pattern, update to 1.17.0 or newer. A diagnostics download reports the address in use under `mqtt_status` > `broker`, which is the fastest way to tell this apart from a credential problem.

</details>

<details>
<summary><b>Update credentials (manual re-auth)</b></summary>

Use the integration menu (not the options dialog):

**Settings > Devices & Services > EcoFlow Energy > 3-dot menu > Reconfigure**

- German UI label: **Neu konfigurieren**
- This opens the manual credential update flow for Access Key / Secret Key (and Enhanced credentials if enabled)

</details>

<details>
<summary><b>"Authentication expired" after restart</b></summary>

This notification can appear when your IoT Developer API key does not have access to the configured devices. The integration uses two credential sets:

- **Access Key / Secret Key** (IoT Developer Portal) - used for HTTP data polling
- **Email / Password** (Enhanced Mode only) - used for MQTT real-time data

If the devices are not linked to the API key, HTTP polling fails with error 1006 ("device not allowed"). In Enhanced Mode, MQTT data still works fine, but the repeated HTTP errors used to trigger a false re-authentication prompt.

**To fix:**

1. Log in at [developer.ecoflow.com](https://developer.ecoflow.com)
2. Go to "Devices" and verify both your API key and your devices are listed
3. Make sure the Developer Portal account uses the **same email** as your EcoFlow App account - devices are linked automatically when the accounts match
4. If the accounts differ, bind the devices manually via their serial numbers

Since v1.8.3, the integration handles this gracefully: error 1006 is logged once with a clear message and does not trigger re-authentication. Since v1.30.0, a Standard Mode device that is refused this way and sends no push data shows unavailable after three polls instead of keeping its last readings.

**PowerOcean variants with serial prefix `J327`, `J32D` or `J32E`:** the Developer Portal currently offers no way to link these devices to an API key, so Standard Mode entities stay unavailable (error 1006). This is an EcoFlow API limitation, not a configuration problem. Use Enhanced Mode for these devices - it delivers full real-time data.

</details>

<details>
<summary><b>Enhanced Mode issues</b></summary>

- Verify EcoFlow email and password
- Requires `cryptography` package (included in HA Core)
- Check logs for "Enhanced login failed" or "decryption failed"

</details>

<details>
<summary><b>Download diagnostics</b></summary>

**Settings > Devices & Services > EcoFlow Energy > 3-dot menu > Download Diagnostics** - connection status, data freshness, no credentials exposed.

Have a quick look through the file before you attach it to a public issue. The redaction removes the keys, the account and every serial shape it knows, and it is checked against every recording on file, but a field EcoFlow adds later is unknown until someone sees it. Treat the redaction as a strong safety net, not as a guarantee.

In Enhanced Mode the download also carries a sample of the raw messages your devices send, including devices that are already supported - a supported device is not a dead end for improving it. The **Record extra diagnostic data for 24 hours** option in the integration options only makes that sample larger: more frames per message type, more message types and more room for the settings you change in the EcoFlow app. Switch it on when an issue asks for it and take the download while it is still running. It stops by itself after 24 hours and never sends anything to your devices.

</details>
