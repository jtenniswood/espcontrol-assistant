# EspControl Integration

<img src="https://raw.githubusercontent.com/jtenniswood/espcontrol-integration/main/brand/icon.png" alt="EspControl" width="128" height="128">

Connect your EspControl panels to Home Assistant. Pick entities for your panel layout, control the display, and back up its configuration.

[![Open EspControl in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=jtenniswood&repository=espcontrol-integration&category=integration)

## Install with HACS

Requires Home Assistant **2026.8.0 or later**, HACS, and a panel with [compatible EspControl firmware](docs/compatibility.md).

1. Click the badge above to open EspControl in HACS. Confirm adding the repository if prompted, then choose **Download**.
2. Restart Home Assistant. Under **Settings → Devices & services**, confirm the discovered **EspControl** panel. If it doesn't appear, choose **Add Integration → EspControl** and enter the panel's device ID and network address.
3. Keep the same panel connected through **ESPHome** and enable **Allow the device to perform Home Assistant actions**. On the EspControl device page, select **Visit** to open the panel configurator.

If the button doesn't open the repository, go to **HACS → ⋮ → Custom repositories** and add `https://github.com/jtenniswood/espcontrol-integration` as an **Integration**.

## What you can do

- **Build your panel layout.** Search for Home Assistant entities by name, room, or device in the panel configurator. The picker uses your existing ESPHome connection without asking for a Home Assistant token.
- **Control and monitor your panel.** Adjust the backlight, use the panel's controls in automations, and check its sensors from the EspControl device page in Home Assistant.
- **See recent sensor trends.** On supported firmware, numeric sensor cards can fill in their graphs from Home Assistant History.
- **Automate the display.** Open a subpage, show an entity popup, return to the home screen, or send a reminder from a Home Assistant automation.
- **Set up speaker groups.** Use **Add speaker group** to choose compatible speakers from the same music system for your panel's media card.
- **Back up your layout and settings.** In the panel's **Configure** dialog, turn on **Save a daily panel backup**. Home Assistant keeps the latest seven successful days in the folder shown in **Configure**. For a protected panel, enter its web sign-in. To restore a saved file, open **System → Backup → Import** in the panel configurator.

## More information

- [EspControl user guides](https://espcontrol.app/)
- [Firmware compatibility and troubleshooting](docs/compatibility.md)
- [Architecture, development, and releases](docs/architecture.md)
