# BTicino Classe 100X for Home Assistant

Custom integration (version 0.4.1) for the BTicino Classe 100X video door entry
unit. It signs in to your BTicino/Legrand account and registers with the door
unit over SIP/TLS. It then exposes the following in Home Assistant:

- a WebRTC **camera** with live video and door audio;
- a **ring event** and a device trigger for automations;
- one **door release button** per selected lock;
- a **staircase relay** button (the star key) when Door Entry shows that command;
- **Start / End monitoring** buttons;
- a session **binary sensor** and diagnostic sensors;
- a Lovelace card (`custom:bticino-c100x-card`) with two-way audio.

Originally based on alpichlabs/ha-bticino-c100x; this version is a clean-room reimplementation.

Staircase relay button, based on #11 by @fran33git. The button uses the name set
for that command in Door Entry, or `Staircase` when no name is available. Other
homepage commands are not exposed.

## Installation

1. HACS → Integrations → custom repository → add this repository (category
   *Integration*), install, restart Home Assistant. Or copy
   `custom_components/bticino_c100x` into your `config/custom_components/`.
2. Settings → Devices & services → Add integration → **BTicino C100X**.
3. Sign in with the e-mail and password of the BTicino Door Entry app. The
   e-mail, in lower case, is the entry's unique id. You can add each account only once.
4. Pick the installation (home), then the door releases to expose.
5. Optionally configure TURN (see below).

The integration requests a client certificate for SIP and stores it under
`.storage/bticino_c100x/<entry_id>/` with mode 0600. It renews the certificate within 30 days of expiry.
Removing the entry deletes these files.

## Lovelace card

The card resource is registered automatically. Add it like this (the entity ids are examples; use your own):

```yaml
type: custom:bticino-c100x-card
camera_entity: camera.citofono
start_entity: button.citofono_start_monitoring
end_entity: button.citofono_end_monitoring
release_entity: button.citofono_open_door
# optional: session_entity, entry_id, title
```

The microphone needs HTTPS (a secure browser context). You can only enable it while video is live.

## TURN option (remote viewing)

On the local network, or with a public IP, STUN is enough. Behind CGNAT or a
strict firewall, add a Cloudflare Realtime TURN key in the "Remote viewing
relay" step, or later in the options. You need the TURN **key id** and its **API token**.
The integration then mints short-lived TURN credentials. It offers them to both the
browser and the server side of the WebRTC connection. If you leave both fields empty,
TURN stays off. The token is stored in the config entry. It never appears in logs or diagnostics.

## Diagnostics and logging

*Download diagnostics* returns the connection, SIP and session state with all
credentials redacted. For verbose logs:

```yaml
logger:
  logs:
    custom_components.bticino_c100x: debug
```

## Limitations

- Built and tested only against the Classe 100X (firmware 1.x) protocol.
- The integration depends on BTicino's cloud for login, certificates and SIP
  account provisioning. A cloud outage stops new sessions.
- Only one monitoring session runs at a time, with one active microphone owner.
- Video is H.264 passthrough. Browsers without H.264 WebRTC support cannot show it.
- Incoming rings are reported as events but cannot be answered from Home
  Assistant. The SIP leg of this integration answers them with Busy; the
  official app keeps working alongside it.
- The protocol is reverse-engineered and may break when BTicino changes their service.

## License

MIT, see [LICENSE](LICENSE). The Legrand/BTicino application identifiers in
`custom_components/bticino_c100x/legrand_constants.py` belong to Legrand and are
not covered by the MIT license.
